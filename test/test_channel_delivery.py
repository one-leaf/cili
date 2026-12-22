"""通道出站投递注册表：后台唤醒回合把回复推回 QQ / 微信 / 邮件。"""

import asyncio
from types import SimpleNamespace

import core.channel_delivery as cd
from core.output_sink import OutputSink


class _SyncFuture:
    def __init__(self, value=None):
        self._value = value

    def result(self, timeout=None):
        return self._value


def _run_coroutine_now(coro, loop):
    """把 run_coroutine_threadsafe 换成本线程同步执行（测试不走真实宿主 loop）。"""
    return _SyncFuture(asyncio.run(coro))


def test_register_and_deliver():
    seen = []
    old = dict(cd._DELIVERERS)
    try:
        cd._DELIVERERS.clear()  # 隔离其他测试模块导入接入端时已注册的投递器
        cd.register_channel_deliverer("qq", lambda a, c, t: seen.append((a, c, t)) or True)
        assert cd.has_channel_deliverer("qq")
        assert cd.has_channel_deliverer("wechat") is False
        assert cd.deliver_channel_text("qq", "acc", "u1", "hi") is True
        assert seen == [("acc", "u1", "hi")]
        # 参数缺失 / 未登记通道不投递
        assert cd.deliver_channel_text("qq", "", "u1", "hi") is False
        assert cd.deliver_channel_text("wechat", "acc", "u1", "hi") is False
    finally:
        cd._DELIVERERS.clear()
        cd._DELIVERERS.update(old)


def test_deliverer_exception_returns_false():
    old = dict(cd._DELIVERERS)
    try:
        def boom(a, c, t):
            raise RuntimeError("network down")
        cd.register_channel_deliverer("qq", boom)
        assert cd.deliver_channel_text("qq", "acc", "u1", "hi") is False
    finally:
        cd._DELIVERERS.clear()
        cd._DELIVERERS.update(old)


def test_build_channel_sink_buffers_forwards_and_delivers(monkeypatch):
    delivered = []
    monkeypatch.setattr(
        cd, "deliver_channel_text",
        lambda ch, acc, chat, text: delivered.append((ch, acc, chat, text)) or True)
    base_texts, base_done = [], []
    base = OutputSink(on_text=base_texts.append,
                      on_turn_complete=lambda: base_done.append(True))

    sink = cd.build_channel_sink("qq", "acc", "u1", base=base)
    sink.on_text("工作流")
    sink.on_text("运行完成")
    # 重试清屏哨兵：清空缓冲，不把旧片段推给通道
    sink.on_text("\x00RETRY_CLEAR\x00")
    sink.on_text("最终结果")
    assert not delivered
    sink.on_turn_complete()
    assert delivered == [("qq", "acc", "u1", "最终结果")]
    assert base_texts == ["工作流", "运行完成", "\x00RETRY_CLEAR\x00", "最终结果"]
    assert base_done == [True]

    # 空文本不推送
    sink.on_turn_complete()
    assert len(delivered) == 1


def test_interfaces_register_deliverers_on_import():
    import core.interfaces.email  # noqa: F401
    import core.interfaces.qq  # noqa: F401
    import core.interfaces.wechat  # noqa: F401

    assert cd.has_channel_deliverer("qq")
    assert cd.has_channel_deliverer("wechat")
    assert cd.has_channel_deliverer("email")


def test_deliver_qq_text(monkeypatch):
    from core.interfaces.qq.service import deliver_qq_text

    sent = []

    class FakeApi:
        async def send_text(self, chat_type, chat_id, content, *, markdown=False, **kw):
            sent.append((chat_type, chat_id, content, markdown))

    rt = SimpleNamespace(
        api=FakeApi(), cfg=SimpleNamespace(msg_format="markdown"),
        loop=SimpleNamespace(is_closed=lambda: False))
    monkeypatch.setattr("core.interfaces.qq.service._hosts",
                        {"acc": SimpleNamespace(runtime=rt)})
    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", _run_coroutine_now)

    assert deliver_qq_text("acc", "u1", "工作流完成") is True
    assert sent and sent[0][:2] == ("c2c", "u1")
    assert "工作流完成" in sent[0][2]
    # 账号未启动 / 未知账号
    assert deliver_qq_text("missing", "u1", "x") is False


def test_deliver_wechat_text(monkeypatch):
    from core.interfaces.wechat.service import deliver_wechat_text

    sent = []

    class FakeOutbound:
        async def send_text(self, user_id, text, *, reserve=0):
            sent.append((user_id, text, reserve))
            return True

    rt = SimpleNamespace(
        outbound=FakeOutbound(), cfg=SimpleNamespace(text_chunk_limit=1800),
        loop=SimpleNamespace(is_closed=lambda: False))
    monkeypatch.setattr("core.interfaces.wechat.service._hosts",
                        {"acc": SimpleNamespace(runtime=rt)})
    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", _run_coroutine_now)

    assert deliver_wechat_text("acc", "u1", "工作流完成") is True
    assert sent == [("u1", "工作流完成", 0)]
    assert deliver_wechat_text("missing", "u1", "x") is False


def test_deliver_email_text(monkeypatch):
    from core.interfaces.email.service import deliver_email_text

    sent = []

    class FakeClient:
        def send(self, msg):
            sent.append(msg)

    class FakeLoop:
        def is_closed(self):
            return False

        async def run_in_executor(self, executor, fn):
            return fn()

    cfg = SimpleNamespace(
        label="Cili", email_address="bot@example.com",
        max_outbound_files=3, max_outbound_bytes=1024 * 1024)
    rt = SimpleNamespace(cfg=cfg, client=FakeClient(), loop=FakeLoop())
    monkeypatch.setattr("core.interfaces.email.service._hosts",
                        {"acc": SimpleNamespace(runtime=rt)})
    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", _run_coroutine_now)

    assert deliver_email_text("acc", "user@example.com", "工作流完成") is True
    assert len(sent) == 1
    assert sent[0]["To"] == "user@example.com"
    assert sent[0]["Auto-Submitted"] == "auto-replied"
    assert "工作流完成" in sent[0].get_content()
    assert deliver_email_text("missing", "user@example.com", "x") is False


def test_unimported_runtime_missing_returns_false(monkeypatch):
    from core.interfaces.qq.service import deliver_qq_text

    monkeypatch.setattr("core.interfaces.qq.service._hosts", {})
    assert deliver_qq_text("acc", "u1", "x") is False