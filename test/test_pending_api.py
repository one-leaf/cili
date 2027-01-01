"""通用待答接口（GET /pending, POST /pending/{id}/resolve）与旧接口兼容测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import web.routes_ask_user as routes_ask_user
import web.routes_pending as routes_pending
from core.pending import PendingHub, PendingInteraction
from core.pending.model import KIND_APPROVAL, KIND_QUESTION


QUESTIONS = [{
    "question": "选择部署方式？",
    "header": "部署",
    "options": [
        {"label": "本地", "description": "本地部署"},
        {"label": "云端", "description": "云端部署"},
    ],
}]


def _item(request_id, kind=KIND_QUESTION, tool_use_id="tu1", call_index=0):
    return PendingInteraction(
        request_id=request_id,
        session_key="ws:sess",
        turn_id="turn1",
        tool_use_id=tool_use_id,
        tool_name="ask_user" if kind == KIND_QUESTION else "bash",
        call_index=call_index,
        kind=kind,
        interface="web",
        card={"questions": QUESTIONS} if kind == KIND_QUESTION else {
            "questions": [{"question": "运行命令？", "header": "权限确认",
                           "intent": {"kind": "approval"}}]
        },
    )


def _runner(hub):
    calls = {"stop": 0}

    def _stop():
        calls["stop"] += 1

    runner = SimpleNamespace(
        workspace_uuid="ws",
        session=SimpleNamespace(metadata={}, session_id="sess"),
        pending_hub=hub,
        pending_session_key=hub.session_key,
        stop=_stop,
        _stop_calls=calls,
    )
    return runner


@pytest.fixture
def patched(monkeypatch):
    holder = {}

    async def _get_runner(ws, sid):
        return holder["runner"]

    monkeypatch.setattr(routes_pending, "_get_or_create_runner", _get_runner)
    return holder


def test_get_and_resolve_question(patched):
    hub = PendingHub("ws:sess")
    hub.register(_item("q1"))
    patched["runner"] = _runner(hub)

    snap = asyncio.run(routes_pending.get_pending("ws", "sess"))
    assert snap["total"] == 1
    assert snap["head_request_id"] == "q1"
    assert snap["pending"][0]["kind"] == "question"

    req = routes_pending.ResolvePendingRequest(
        answers=[{"id": 0, "selected": ["本地"], "custom": ""}]
    )
    res = asyncio.run(routes_pending.resolve_pending("ws", "sess", "q1", req))
    assert res["accepted"] is True
    assert res["outcome"] == "answered"
    assert hub.has_pending() is False

    with pytest.raises(HTTPException) as exc:
        asyncio.run(routes_pending.resolve_pending("ws", "sess", "q1", req))
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "already_handled"


def test_resolve_validation_and_kind_mismatch(patched):
    hub = PendingHub("ws:sess")
    hub.register(_item("q1"))
    patched["runner"] = _runner(hub)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(routes_pending.resolve_pending(
            "ws", "sess", "q1", routes_pending.ResolvePendingRequest(decision="approve")))
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        asyncio.run(routes_pending.resolve_pending(
            "ws", "sess", "q1", routes_pending.ResolvePendingRequest(answers=[])))
    assert exc.value.status_code == 400
    # 未结算、无冲突
    assert hub.has_request("q1")


def test_resolve_approval_abort_calls_stop(patched):
    hub = PendingHub("ws:sess")
    hub.register(_item("a1", kind=KIND_APPROVAL, tool_use_id="tu-a"))
    patched["runner"] = _runner(hub)
    res = asyncio.run(routes_pending.resolve_pending(
        "ws", "sess", "a1",
        routes_pending.ResolvePendingRequest(decision="abort")))
    assert res["outcome"] == "aborted"
    assert patched["runner"]._stop_calls["stop"] == 1


def test_old_ask_user_endpoint_routes_request_id_to_hub(monkeypatch):
    hub = PendingHub("ws:sess")
    hub.register(_item("q-live"))
    runner = _runner(hub)

    async def _get_runner(ws, sid):
        return runner

    claimed = []
    monkeypatch.setattr(routes_ask_user, "_get_or_create_runner", _get_runner)
    monkeypatch.setattr(routes_ask_user, "_claim_session_run", lambda key: claimed.append(key) or True)

    req = routes_ask_user.AnswerAskUserRequest(
        request_id="q-live", answers=[{"id": 0, "selected": ["云端"], "custom": ""}],
    )
    res = asyncio.run(routes_ask_user.answer_ask_user("ws", "sess", req))
    assert res["accepted"] is True
    assert res["request_id"] == "q-live"
    assert claimed == []  # live hub 路径不得认领会话 / 启动新回合
    assert hub.has_pending() is False


def test_old_ask_user_endpoint_requires_some_id(monkeypatch):
    hub = PendingHub("ws:sess")
    runner = _runner(hub)

    async def _get_runner(ws, sid):
        return runner

    monkeypatch.setattr(routes_ask_user, "_get_or_create_runner", _get_runner)
    req = routes_ask_user.AnswerAskUserRequest(answer="x")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(routes_ask_user.answer_ask_user("ws", "sess", req))
    assert exc.value.status_code == 400
