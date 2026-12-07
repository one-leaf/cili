"""web.presence：本机订阅计数与心跳文件（启动复用判定的基础）。"""

import os
import time

import pytest

from web import presence


@pytest.fixture(autouse=True)
def _isolated_presence(monkeypatch, tmp_path):
    """隔离全局计数与心跳文件路径。"""
    monkeypatch.setattr(presence, "PRESENCE_FILE", tmp_path / "web_presence.json")
    with presence._lock:
        presence._local_clients.clear()
    yield
    with presence._lock:
        presence._local_clients.clear()


def test_local_client_counting():
    assert presence.has_local_client() is False

    presence.register("127.0.0.1")
    presence.register("127.0.0.1")
    assert presence.has_local_client() is True

    presence.unregister("127.0.0.1")
    assert presence.has_local_client() is True  # 两个页面还剩一个
    presence.unregister("127.0.0.1")
    assert presence.has_local_client() is False


def test_remote_host_not_counted():
    presence.register("10.0.0.5")
    assert presence.has_local_client() is False
    presence.unregister("10.0.0.5")


def test_touch_requires_local_client(tmp_path):
    path = tmp_path / "web_presence.json"
    presence.touch()
    assert not path.exists()  # 没有本机页面不写文件

    presence.register("127.0.0.1")
    presence.touch()
    assert path.exists()


def test_presence_exists_ttl_and_cleanup(tmp_path):
    path = tmp_path / "web_presence.json"
    path.write_text("{}", encoding="utf-8")
    assert presence.presence_exists() is True

    stale = time.time() - presence.PRESENCE_TTL_SECONDS - 5
    os.utime(path, (stale, stale))
    assert presence.presence_exists() is False
    assert not path.exists()  # 陈旧文件被清理


def test_boot_id_shape():
    assert len(presence.BOOT_ID) == 32
    int(presence.BOOT_ID, 16)  # 合法的 uuid4().hex


def test_sse_stream_registers_presence_and_sends_hello():
    """事件流首帧 retry + hello；连接存续期间计入本机 presence，关闭即移除。"""
    import asyncio
    import json
    from types import SimpleNamespace

    from web.routes_chat import stream_global_events

    async def run():
        request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
        resp = await stream_global_events(workspace_uuid="", request=request)
        agen = resp.body_iterator
        retry = await agen.__anext__()
        hello = await agen.__anext__()
        assert retry.startswith("retry:")
        payload = json.loads(hello.removeprefix("data: ").strip())
        assert payload["type"] == "hello"
        assert payload["boot_id"] == presence.BOOT_ID
        assert presence.has_local_client() is True
        await agen.aclose()
        assert presence.has_local_client() is False

    asyncio.run(run())