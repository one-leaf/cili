"""共享回合末交付骨架（core.interfaces.common.outbox_delivery）。

QQ 与微信的 ``_deliver_outbox`` 现在只是两个回调；这里直接测骨架，
覆盖三端共用的产品规则：配额清零、超限提示、单件失败不中断、回执落库。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core import outbox
from core.interfaces.common.outbox_delivery import deliver_outbox


class MediaError(Exception):
    pass


@pytest.fixture
def session():
    """接住 ``add_message`` 的会话替身（交付回执经此落库）。"""
    messages: list[tuple] = []
    return SimpleNamespace(
        add_message=lambda role, content, meta=None, flush=False: messages.append(
            (role, content, meta)
        ),
        _events=messages,
    )


@pytest.fixture(autouse=True)
def clean_outbox():
    outbox.clear()
    yield
    outbox.clear()


def _enqueue(key: str, *paths: str) -> None:
    for p in paths:
        outbox.enqueue_file(key, p, note="")


def _run(session, key, *, quota=2, ready=True, fail=(), notify=None, quota_reason="配额"):
    sent = []

    async def send_file(f):
        if f.path in fail:
            raise MediaError(f"boom {f.path}")
        sent.append(f.path)

    notes: list[str] = []

    async def _notify(text):
        notes.append(text)
        if notify:
            await notify(text)

    outcome = asyncio.run(deliver_outbox(
        session_key=key,
        session=session,
        channel_ready=ready,
        quota_limit=lambda: quota,
        send_file=send_file,
        notify=_notify,
        log_tag="test",
        media_error_cls=MediaError,
        quota_exhausted_text="⚠️ 配额用尽",
        quota_exhausted_reason=quota_reason,
    ))
    return outcome, notes


def test_nothing_to_send_is_noop(session):
    outcome, notes = _run(session, "k")
    assert outcome.sent == [] and notes == []
    assert session._events == []


def test_sends_within_quota(session):
    _enqueue("k", "a.txt", "b.txt")
    outcome, notes = _run(session, "k", quota=2)
    assert outcome.sent == ["a.txt", "b.txt"]
    assert notes == []
    assert session._events == []


def test_over_quota_warns_and_records(session):
    _enqueue("k", "a.txt", "b.txt", "c.txt")
    outcome, notes = _run(session, "k", quota=2)
    assert outcome.sent == ["a.txt", "b.txt"]
    assert notes == ["⚠️ 本轮只能发 2 个文件，其余 1 个未发出。"]
    assert outcome.skipped == ["c.txt"]
    assert session._events  # 回执落库
    assert "配额" in session._events[0][2]["delivery_notice"]["reason"]


def test_quota_exhausted_sends_notice_and_records(session):
    _enqueue("k", "a.txt")
    outcome, notes = _run(session, "k", quota=0, quota_reason="本轮被动回复配额已用尽")
    assert outcome.sent == []
    assert notes == ["⚠️ 配额用尽"]
    assert session._events[0][2]["delivery_notice"]["reason"] == "本轮被动回复配额已用尽"


def test_channel_not_ready_drops_and_records(session):
    _enqueue("k", "a.txt")
    outcome, notes = _run(session, "k", ready=False)
    assert outcome.sent == [] and notes == []
    assert session._events[0][2]["delivery_notice"]["reason"] == "发送通道未就绪"


def test_single_file_failure_does_not_stop_batch(session):
    _enqueue("k", "a.txt", "b.txt")
    outcome, notes = _run(session, "k", quota=2, fail={"a.txt"})
    assert outcome.sent == ["b.txt"]
    assert outcome.skipped == ["a.txt"]
    assert any("boom a.txt" in n for n in notes)
    assert session._events  # 失败也落回执
