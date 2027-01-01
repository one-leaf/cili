"""待答生命周期：删除 / clear / revert / 迁移冻结 / LRU / 导出导入 / fork 不复制。"""

from __future__ import annotations

import asyncio
import io
import json
import shutil
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from core.pending import KIND_APPROVAL, PendingHub, PendingInteraction
from core.pending.lookup import register_hub, unregister_hub
from core.pending.store import build_payload, pending_path, write_pending_file
from core.session.pending_lifecycle import (
    cancel_pending_for_runner,
    cancel_pending_for_store_path,
)
from core.session.session import SessionStore, session_key
from core.session.session_purge import purge_session


def _item(rid: str = "a1", tool_use_id: str = "tu1"):
    return PendingInteraction(
        request_id=rid,
        session_key="ws:s1",
        turn_id="t1",
        tool_use_id=tool_use_id,
        tool_name="bash",
        call_index=0,
        kind=KIND_APPROVAL,
        payload={"decision_id": "d1"},
    )


def _offline_config():
    from core.config import AgentConfig, Config, ModelSpec, ProviderConfig, SystemConfig

    return Config(
        providers={"test": ProviderConfig(
            protocol="anthropic",
            api_key="test-key",
            base_url="http://localhost:9999",
            models={"test": ModelSpec(
                name="test-model", max_output_tokens=4096,
                max_context_tokens=256000,
            )},
        )},
        agents={"master": AgentConfig(model="test/test")},
        system=SystemConfig(),
    )


def _start_waiter(hub: PendingHub, rid: str):
    out = {}
    th = threading.Thread(target=lambda: out.setdefault("res", hub.wait(rid, timeout=3)), daemon=True)
    th.start()
    return th, out


def test_cancel_pending_for_runner_wakes_waiter_and_stops_coordinator():
    hub = PendingHub("ws:s1")
    hub.register(_item())
    th, out = _start_waiter(hub, "a1")
    stopped = {"n": 0}
    coord = SimpleNamespace(request_stop=lambda: stopped.__setitem__("n", stopped["n"] + 1))
    runner = SimpleNamespace(pending_hub=hub, _active_tool_coordinator=coord)
    count = cancel_pending_for_runner(runner, source="delete")
    assert count == 1
    assert stopped["n"] == 1
    th.join(timeout=3)
    assert not th.is_alive()
    assert out["res"].outcome == "cancelled"
    assert out["res"].source == "delete"
    assert hub.has_pending() is False


def test_session_store_clear_cancels_live_hub_and_removes_pending_file(tmp_path):
    store = SessionStore.create_new_session(tmp_path / "sessions", "clear")
    store.add_message("user", "hi", flush=True)
    store.save(force=True)
    hub = PendingHub("ws:clear", store_path=pending_path(store.session_dir))
    register_hub("ws:clear", hub)
    try:
        hub.register(_item())
        th, out = _start_waiter(hub, "a1")
        store.clear()
        th.join(timeout=3)
        assert not th.is_alive()
        assert out["res"].outcome == "cancelled"
        assert hub.has_pending() is False
        assert not pending_path(store.session_dir).exists()
        assert store.messages == []
    finally:
        unregister_hub("ws:clear", hub)


def test_cancel_pending_for_store_path_matches_only_target(tmp_path):
    sdir = tmp_path / "sessions" / "s1"
    sdir.mkdir(parents=True)
    p1 = pending_path(sdir)
    write_pending_file(p1, build_payload("s1", [_item()]))
    h1 = PendingHub("ws:s1", store_path=p1)
    h1.register(_item())
    h2 = PendingHub("ws:s2", store_path=tmp_path / "sessions" / "s2" / "pending.json")
    h2.register(_item("a2"))
    register_hub("ws:s1", h1)
    register_hub("ws:s2", h2)
    try:
        count = cancel_pending_for_store_path(sdir)
        assert count == 1
        assert not h1.has_pending()
        assert h2.has_request("a2")
        assert not p1.exists()
    finally:
        unregister_hub("ws:s1", h1)
        unregister_hub("ws:s2", h2)


def test_purge_session_cancels_pending_then_deletes(tmp_path):
    from core.session.session_registry import HostedSession, registry

    sessions_dir = tmp_path / "sessions"
    store = SessionStore.create_new_session(sessions_dir, "del")
    store.add_message("user", "hi", flush=True)
    store.save(force=True)
    sid = store.session_id
    ws = "ws-purge"
    key = session_key(ws, sid)
    hub = PendingHub(key, store_path=pending_path(store.session_dir))
    hub.register(_item())
    th, out = _start_waiter(hub, "a1")
    calls = {"stop": 0, "cleanup": 0}
    runner = SimpleNamespace(
        pending_hub=hub,
        pending_session_key=key,
        _active_tool_coordinator=None,
        _running=True,
        is_running=lambda: runner._running,
        stop=lambda: (calls.__setitem__("stop", calls["stop"] + 1),
                      setattr(runner, "_running", False)),
        cleanup=lambda: (calls.__setitem__("cleanup", calls["cleanup"] + 1),
                         unregister_hub(key, hub)),
    )
    snapshot = dict(registry._hosted)
    try:
        registry._hosted[key] = HostedSession(key=key, runner=runner)
        purge_session(ws, sid, sessions_dir)
        th.join(timeout=3)
        assert not th.is_alive()
        assert out["res"].outcome == "cancelled"
        assert calls["stop"] == 1
        assert calls["cleanup"] == 1
        assert key not in registry._hosted
        assert hub.has_pending() is False
        assert not store.session_dir.exists()
    finally:
        registry._hosted.clear()
        registry._hosted.update(snapshot)
        unregister_hub(key, hub)


def test_remove_workspace_cancels_pending_and_stops_runners():
    from core.session.session_registry import HostedSession, registry

    key = "ws-mig:sid1"
    hub = PendingHub(key)
    hub.register(_item())
    th, out = _start_waiter(hub, "a1")
    calls = {"stop": 0, "cleanup": 0}
    runner = SimpleNamespace(
        pending_hub=hub,
        pending_session_key=key,
        _active_tool_coordinator=None,
        _running=True,
        is_running=lambda: runner._running,
        stop=lambda: (calls.__setitem__("stop", calls["stop"] + 1),
                      setattr(runner, "_running", False)),
        cleanup=lambda: (calls.__setitem__("cleanup", calls["cleanup"] + 1),
                         unregister_hub(key, hub)),
    )
    snapshot = dict(registry._hosted)
    try:
        registry._hosted[key] = HostedSession(key=key, runner=runner)
        registry.remove_workspace("ws-mig")
        th.join(timeout=3)
        assert not th.is_alive()
        assert out["res"].outcome == "cancelled"
        assert calls["stop"] == 1
        assert calls["cleanup"] == 1
        assert key not in registry._hosted
    finally:
        registry._hosted.clear()
        registry._hosted.update(snapshot)
        unregister_hub(key, hub)


def test_lru_does_not_evict_runner_with_live_pending():
    from core.session.session_registry import HostedSession, registry

    snap_hosted = dict(registry._hosted)
    snap_access = dict(registry._access)
    old_max = registry.max_runners
    try:
        registry._hosted.clear()
        registry._access.clear()
        registry.max_runners = 2
        hub = PendingHub("ws-pending:sid")
        hub.register(_item())
        runner = SimpleNamespace(
            pending_hub=hub,
            pending_session_key="ws-pending:sid",
            is_running=lambda: False,
            cleanup=lambda: None,
        )
        registry._hosted["ws-pending:sid"] = HostedSession(key="ws-pending:sid", runner=runner)
        registry._access["ws-pending:sid"] = 1.0
        for i in range(2):
            k = f"ws-idle:{i}"
            idle = SimpleNamespace(
                pending_hub=None,
                pending_session_key=k,
                is_running=lambda: False,
                cleanup=lambda: None,
            )
            registry._hosted[k] = HostedSession(key=k, runner=idle)
            registry._access[k] = 10.0 + i
        registry.evict_idle()
        assert "ws-pending:sid" in registry._hosted
        assert len(registry._hosted) == 2
        assert "ws-idle:0" not in registry._hosted
    finally:
        registry.max_runners = old_max
        registry._hosted.clear()
        registry._hosted.update(snap_hosted)
        registry._access.clear()
        registry._access.update(snap_access)


def test_revert_route_cancels_pending_and_stops_runner(tmp_path, monkeypatch):
    import web.routes_chat as routes
    from core.turn.turn_queue import turn_queue

    hub = PendingHub("ws-rev:sid")
    hub.register(_item())
    th, out = _start_waiter(hub, "a1")
    calls = {"stop": 0, "revert": []}
    session = SimpleNamespace(
        metadata={},
        messages=[{"meta": {"id": "m1"}}],
        revert_to_message=lambda msg_id: (calls["revert"].append(msg_id) or 2),
    )
    runner = SimpleNamespace(
        pending_hub=hub,
        pending_session_key="ws-rev:sid",
        _active_tool_coordinator=None,
        session=session,
        _running=True,
        is_running=lambda: runner._running,
        stop=lambda: (calls.__setitem__("stop", calls["stop"] + 1),
                      setattr(runner, "_running", False)),
    )
    fake_registry = SimpleNamespace(get=lambda key: runner if key == "ws-rev:sid" else None)
    monkeypatch.setattr(routes, "registry", fake_registry)
    req = routes.RevertRequest(msg_id="m1")
    try:
        res = asyncio.run(routes.revert_to_message("ws-rev", "sid", req, ws_dir=tmp_path))
        assert res["success"] is True
        assert res["deleted_count"] == 2
        assert calls["stop"] == 1
        assert calls["revert"] == ["m1"]
        th.join(timeout=3)
        assert not th.is_alive()
        assert out["res"].outcome == "cancelled"
        assert hub.has_pending() is False
    finally:
        turn_queue.clear("ws-rev:sid")
        unregister_hub("ws-rev:sid", hub)


def test_export_excludes_pending_json_and_import_ignores_it(tmp_path):
    from web import routes_session_admin as admin

    ws = tmp_path / "ws"
    ws_dir = ws / ".cili"
    sessions_dir = ws_dir / "sessions"
    store = SessionStore.create_new_session(sessions_dir, "导出待答")
    store.add_message("user", "hi", flush=True)
    store.add_message("assistant", "ok", flush=True)
    store.save(force=True)
    write_pending_file(pending_path(store.session_dir), build_payload(store.session_id, [_item()]))

    meta = {"name": "导出待答", "metadata": {}}
    data = admin._build_session_zip(store.session_dir, "test-workspace", meta)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = set(zf.namelist())
        assert "pending.json" not in names
        assert "messages.jsonl" in names

    # 构造意外带 pending.json 的归档：导入必须忽略
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(buf, "w") as dst:
        for name in src.namelist():
            dst.writestr(name, src.read(name))
        dst.writestr("pending.json", json.dumps({"version": 1, "items": [{"request_id": "x"}]}))
    imported = admin._import_zip_bytes(
        buf.getvalue(), sessions_dir, "x.zip", workspace_dir=ws,
    )
    assert not pending_path(imported.session_dir).exists()
    assert pending_path(imported.session_dir).parent == imported.session_dir


def test_export_route_rejects_running_or_pending_session(tmp_path):
    from core.session.session_registry import HostedSession, registry
    from web.routes_session_admin import export_session

    ws_dir = tmp_path / ".cili"
    sessions_dir = ws_dir / "sessions"
    store = SessionStore.create_new_session(sessions_dir, "busy")
    store.add_message("user", "hi", flush=True)
    store.save(force=True)
    sid = store.session_id
    ws_uuid = "test-workspace"
    key = session_key(ws_uuid, sid)
    hub = PendingHub(key)
    hub.register(_item())
    runner = SimpleNamespace(
        pending_hub=hub,
        pending_session_key=key,
        is_running=lambda: True,
        cleanup=lambda: None,
    )
    snapshot = dict(registry._hosted)
    try:
        registry._hosted[key] = HostedSession(key=key, runner=runner)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(export_session(ws_uuid, sid, ws_dir=ws_dir))
        assert exc.value.status_code == 409
    finally:
        registry._hosted.clear()
        registry._hosted.update(snapshot)


def test_fork_does_not_copy_pending_json(tmp_path):
    import core.config as config_mod
    from core.session.session_runner import SessionRunner
    from core.session.session_registry import registry as reg

    ws = tmp_path / "ws"
    ws.mkdir()
    uuid = "ws-fork-test"
    config_mod.upsert_workspace_entry({
        "uuid": uuid, "workspace_name": "fork", "directory": str(ws),
    })
    runner = None
    fork_id = ""
    try:
        runner = SessionRunner(
            _offline_config(), role="master", cwd=str(ws), workspace_uuid=uuid,
        )
        runner.session.add_message("user", "问", flush=True)
        runner.session.add_message("assistant", "答", flush=True)
        runner.session.save(force=True)
        write_pending_file(
            pending_path(runner.session_dir),
            build_payload(runner.session.session_id, [_item()]),
        )
        res = runner.fork_session(next_steps="")
        assert res.get("status") == "idle"
        fork_id = res["session_id"]
        fork_dir = runner.sessions_dir / fork_id
        assert fork_dir.is_dir()
        assert not pending_path(fork_dir).exists()
        loaded = SessionStore.load_session(fork_id, runner.sessions_dir)
        assert loaded is not None
        assert [m["content"] for m in loaded.messages[:2]] == ["问", "答"]
    finally:
        if fork_id:
            reg.remove(session_key(uuid, fork_id))
        if runner is not None:
            runner.cleanup()
        config_mod.remove_workspace_entry(uuid)
        shutil.rmtree(ws / ".cili", ignore_errors=True)


def test_cancel_pending_for_runner_stops_coordinator_before_cancel_all():
    hub = PendingHub("ws:order")
    hub.register(_item())
    order: list[str] = []
    orig_cancel_all = hub.cancel_all

    def _cancel_all(**kwargs):
        order.append("cancel")
        return orig_cancel_all(**kwargs)

    hub.cancel_all = _cancel_all
    coord = SimpleNamespace(request_stop=lambda: order.append("stop"))
    runner = SimpleNamespace(pending_hub=hub, _active_tool_coordinator=coord)
    cancel_pending_for_runner(runner, source="delete")
    assert order == ["stop", "cancel"]
    assert hub.has_pending() is False


def test_revert_route_invalid_msg_id_does_not_cancel_or_stop(tmp_path, monkeypatch):
    import pytest
    import web.routes_chat as routes

    hub = PendingHub("ws-bad:sid")
    hub.register(_item())
    calls = {"stop": 0, "revert": 0}
    session = SimpleNamespace(
        metadata={},
        messages=[{"meta": {"id": "other"}}],
        revert_to_message=lambda msg_id: calls.__setitem__("revert", calls["revert"] + 1),
    )
    runner = SimpleNamespace(
        pending_hub=hub,
        pending_session_key="ws-bad:sid",
        _active_tool_coordinator=None,
        session=session,
        _running=True,
        is_running=lambda: runner._running,
        stop=lambda: calls.__setitem__("stop", calls["stop"] + 1),
    )
    monkeypatch.setattr(
        routes, "registry",
        SimpleNamespace(get=lambda key: runner if key == "ws-bad:sid" else None),
    )
    try:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(routes.revert_to_message(
                "ws-bad", "sid", routes.RevertRequest(msg_id="missing"), ws_dir=tmp_path,
            ))
        assert exc.value.status_code == 404
        assert calls == {"stop": 0, "revert": 0}
        assert hub.has_request("a1")
    finally:
        unregister_hub("ws-bad:sid", hub)


def test_revert_route_rejects_without_cancel_when_tool_executing(tmp_path, monkeypatch):
    import pytest
    import web.routes_chat as routes

    hub = PendingHub("ws-busy:sid")
    hub.register(_item())
    calls = {"stop": 0}
    session = SimpleNamespace(
        metadata={},
        messages=[{"meta": {"id": "m1"}}],
        revert_to_message=lambda msg_id: 1,
    )
    coord = SimpleNamespace(has_executing_tools=lambda: True)
    runner = SimpleNamespace(
        pending_hub=hub,
        pending_session_key="ws-busy:sid",
        _active_tool_coordinator=coord,
        session=session,
        _running=True,
        is_running=lambda: runner._running,
        stop=lambda: calls.__setitem__("stop", calls["stop"] + 1),
    )
    monkeypatch.setattr(
        routes, "registry",
        SimpleNamespace(get=lambda key: runner if key == "ws-busy:sid" else None),
    )
    try:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(routes.revert_to_message(
                "ws-busy", "sid", routes.RevertRequest(msg_id="m1"), ws_dir=tmp_path,
            ))
        assert exc.value.status_code == 400
        assert calls["stop"] == 0
        assert hub.has_request("a1")
    finally:
        unregister_hub("ws-busy:sid", hub)
