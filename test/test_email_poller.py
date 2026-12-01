"""轮询游标：首次启动跳过历史、逐封推进、UIDVALIDITY 变化重置。"""

import asyncio
import email
import json

from interfaces.email import state as state_mod
from interfaces.email.client import MailItem, PollResult
from interfaces.email.config import EmailConfig
from interfaces.email.cursor import (
    CursorData,
    ignored_events_path,
    load_cursor,
    save_cursor,
)
from interfaces.email.poller import Poller
from interfaces.email.runtime import EmailRuntime

ACCOUNT = "agent@example.com"


class FakeClient:
    def __init__(self, result: PollResult):
        self.result = result
        self.calls: list[dict] = []

    def poll(self, **kwargs):
        self.calls.append(kwargs)
        return self.result


class FakeHandler:
    def __init__(self):
        self.items: list[MailItem] = []

    async def handle(self, item):
        self.items.append(item)


def _runtime(tmp_path, monkeypatch, client) -> EmailRuntime:
    monkeypatch.setattr(state_mod, "DATA_DIR", tmp_path)
    import interfaces.email.cursor as cursor_mod
    monkeypatch.setattr(cursor_mod, "DATA_DIR", tmp_path)
    cfg = EmailConfig(
        id=ACCOUNT, email_address=ACCOUNT, allowed_senders=["me@example.com"],
    )
    return EmailRuntime(
        account_id=ACCOUNT, cfg=cfg, state=None, loop=None, client=client,
    )


def _run(poller: Poller) -> None:
    asyncio.run(poller._poll_once())


class TestFirstRun:
    def test_skips_history_and_saves_cursor(self, tmp_path, monkeypatch):
        client = FakeClient(PollResult(uidvalidity=7, last_uid=99, reset=True, uidnext=100))
        runtime = _runtime(tmp_path, monkeypatch, client)
        handler = FakeHandler()
        _run(Poller(runtime, handler))

        call = client.calls[0]
        assert call["last_uid"] is None
        assert call["uidvalidity"] == 0
        cursor = load_cursor(ACCOUNT)
        assert cursor.uidvalidity == 7
        assert cursor.last_uid == 99
        assert handler.items == []

    def test_uidvalidity_change_resets_without_replay(self, tmp_path, monkeypatch):
        client = FakeClient(PollResult(uidvalidity=8, last_uid=200, reset=True, uidnext=201))
        runtime = _runtime(tmp_path, monkeypatch, client)
        save_cursor(ACCOUNT, CursorData(uidvalidity=7, last_uid=150))
        _run(Poller(runtime, FakeHandler()))

        call = client.calls[0]
        assert call["last_uid"] == 150
        assert call["uidvalidity"] == 7
        cursor = load_cursor(ACCOUNT)
        assert cursor.uidvalidity == 8
        assert cursor.last_uid == 200


class TestNormalPoll:
    def test_advances_cursor_and_dispatches(self, tmp_path, monkeypatch):
        items = [
            MailItem(uid=11, sender="spam@evil.com", reason="spam"),
            MailItem(uid=12, sender="me@example.com", message_id="<m@x>", reason=None),
        ]
        client = FakeClient(PollResult(uidvalidity=7, last_uid=12, items=items))
        runtime = _runtime(tmp_path, monkeypatch, client)
        handler = FakeHandler()
        save_cursor(ACCOUNT, CursorData(uidvalidity=7, last_uid=10))
        _run(Poller(runtime, handler))

        # 放行的进回合，被拦的不进
        assert [i.uid for i in handler.items] == [12]
        cursor = load_cursor(ACCOUNT)
        assert cursor.last_uid == 12
        events = [
            json.loads(line)
            for line in ignored_events_path(ACCOUNT).read_text(encoding="utf-8").splitlines()
        ]
        assert events[-1]["reason"] == "spam"
        assert events[-1]["from"] == "spam@evil.com"

        status = runtime.status
        assert status["last_error"] == ""
        assert status["last_poll_at"]
        assert status["last_uid"] == 12


class TestFetchFailed:
    def test_fetch_failed_does_not_advance_cursor(self, tmp_path, monkeypatch):
        """P1-12：瞬态下载失败不能被当成已处理，否则这封信永久不再出现。"""
        items = [
            MailItem(uid=11, sender="me@example.com", reason="fetch_failed"),
            MailItem(uid=12, sender="me@example.com", message_id="<m@x>", reason=None),
        ]
        client = FakeClient(PollResult(uidvalidity=7, last_uid=12, items=items))
        runtime = _runtime(tmp_path, monkeypatch, client)
        handler = FakeHandler()
        save_cursor(ACCOUNT, CursorData(uidvalidity=7, last_uid=10))
        _run(Poller(runtime, handler))

        assert handler.items == []
        cursor = load_cursor(ACCOUNT)
        assert cursor.last_uid == 10
        assert cursor.uidvalidity == 7
        assert runtime.status["last_error"] == "邮件下载失败"

    def test_fetch_failed_skips_after_retry_limit(self, tmp_path, monkeypatch):
        """连续失败达到上限后跳过毒消息，后面的邮件仍能处理。"""
        items = [
            MailItem(uid=11, sender="me@example.com", reason="fetch_failed"),
            MailItem(uid=12, sender="me@example.com", message_id="<m@x>", reason=None),
        ]
        client = FakeClient(PollResult(uidvalidity=7, last_uid=12, items=items))
        runtime = _runtime(tmp_path, monkeypatch, client)
        handler = FakeHandler()
        save_cursor(ACCOUNT, CursorData(uidvalidity=7, last_uid=10))
        for _ in range(3):
            _run(Poller(runtime, handler))

        assert [item.uid for item in handler.items] == [12]
        cursor = load_cursor(ACCOUNT)
        assert cursor.last_uid == 12
        assert cursor.fetch_failures == {}


class TestDecide:
    def _msg(self, sender="me@example.com", message_id="<abc@x>"):
        raw = (
            f"From: {sender}\r\nTo: agent@example.com\r\n"
            f"Subject: hi\r\nMessage-ID: {message_id}\r\n\r\nbody"
        )
        return email.message_from_string(raw)

    def test_whitelist_gate(self, tmp_path, monkeypatch):
        runtime = _runtime(tmp_path, monkeypatch, FakeClient(PollResult()))
        poller = Poller(runtime, FakeHandler())
        assert poller._classify(self._msg(sender="me@example.com"), 10) is None
        assert poller._classify(self._msg(sender="x@evil.com"), 10) == "not_whitelisted"

    def test_duplicate_gate(self, tmp_path, monkeypatch):
        runtime = _runtime(tmp_path, monkeypatch, FakeClient(PollResult()))
        poller = Poller(runtime, FakeHandler())
        assert poller._classify(self._msg(message_id="<dup@x>"), 10) is None
        assert poller._classify(self._msg(message_id="<dup@x>"), 10) == "duplicate"

    def test_rate_limit_gate(self, tmp_path, monkeypatch):
        runtime = _runtime(tmp_path, monkeypatch, FakeClient(PollResult()))
        runtime.cfg.turns_per_sender_per_hour = 1
        poller = Poller(runtime, FakeHandler())
        assert poller._classify(self._msg(message_id="<a@x>"), 10) is None
        assert poller._classify(self._msg(message_id="<b@x>"), 10) == "rate_limited"


def test_cursor_ignores_non_numeric_failure_keys():
    cursor = CursorData.from_dict({
        "uidvalidity": 7,
        "last_uid": 10,
        "fetch_failures": {"abc": 2, "11": 1},
    })
    assert cursor.fetch_failures == {"11": 1}
