"""image_budget 提供者：预算参数读取、退役记账、提示拼接。

原实现是 TurnExecutor._image_budget_limits / _apply_image_budget /
_append_budget_notice（P2 第 2 步）。底层 apply_image_budget 自身的算法
由 test_image_pipeline 覆盖，这里测提供者的适配与记账。
"""

from types import SimpleNamespace

from core.runtime.providers import image_budget


def _runner(images=None, until=None):
    runner = SimpleNamespace(
        config=SimpleNamespace(images=SimpleNamespace(**(images or {}))),
    )
    if until is not None:
        runner._image_demoted_until = until
    return runner


# ─── budget_limits ───────────────────────────────────────────────────


def test_defaults_when_config_missing():
    runner = SimpleNamespace(config=None)
    limits = image_budget.budget_limits(runner)
    assert limits == {
        "max_images": 100, "hard_limit": 100,
        "max_bytes": 20 * 1024 * 1024, "eviction_batch": 4, "eviction_floor": 3,
    }


def test_reads_configured_values():
    runner = _runner({
        "max_images_per_request": 10,
        "outbound_image_hard_limit": 12,
        "max_request_image_bytes": 1024,
        "eviction_batch": 2,
        "eviction_floor": 1,
    })
    limits = image_budget.budget_limits(runner)
    assert limits["max_images"] == 10
    assert limits["hard_limit"] == 12
    assert limits["max_bytes"] == 1024
    assert limits["eviction_batch"] == 2
    assert limits["eviction_floor"] == 1


def test_zero_and_invalid_fall_back():
    runner = _runner({"max_images_per_request": 0, "eviction_batch": "bad"})
    limits = image_budget.budget_limits(runner)
    assert limits["max_images"] == 100   # or 100 兜底
    assert limits["eviction_batch"] == 4


# ─── append_budget_notice ────────────────────────────────────────────


def _result(*paths):
    return SimpleNamespace(
        removed_images=len(paths),
        removed_paths=list(paths),
        newly_retired_ids=set(),
    )


def test_notice_appends_to_last_user_list_content():
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        {"role": "assistant", "content": "ok"},
    ]
    image_budget.append_budget_notice(messages, _result("/a.png", "/b.png"))
    blocks = messages[0]["content"]
    assert blocks[-1]["type"] == "text"
    assert "[image budget] 2" in blocks[-1]["text"]
    assert '"/a.png"' in blocks[-1]["text"]


def test_notice_wraps_string_content():
    messages = [{"role": "user", "content": "hi"}]
    image_budget.append_budget_notice(messages, _result("/a.png"))
    assert isinstance(messages[0]["content"], list)
    assert messages[0]["content"][0]["text"] == "hi"
    assert "[image budget]" in messages[0]["content"][1]["text"]


def test_notice_truncates_paths_and_counts_rest():
    messages = [{"role": "user", "content": "hi"}]
    image_budget.append_budget_notice(
        messages, _result("/1.png", "/2.png", "/3.png", "/4.png", "/5.png"),
    )
    text = messages[0]["content"][-1]["text"]
    assert "(+2 more)" in text


def test_notice_noop_without_user_message():
    messages = [{"role": "assistant", "content": "ok"}]
    image_budget.append_budget_notice(messages, _result("/a.png"))
    assert messages[0]["content"] == "ok"


# ─── apply_budget ────────────────────────────────────────────────────


def test_apply_budget_latch_advances_watermark(monkeypatch):
    """latch=True 时把新退役的最后一个载体写为水位，并追加提示。"""
    fake = SimpleNamespace(
        removed_images=1, removed_paths=["/a.png"], newly_retired_ids=["id1", "id2"],
    )
    captured = {}

    def fake_apply(messages, **kw):
        captured.update(kw)
        return fake

    monkeypatch.setattr(image_budget, "_apply_budget", fake_apply)
    messages = [{"role": "user", "content": "hi"}]
    runner = _runner()

    image_budget.apply_budget(runner, messages, latch=True)

    assert runner._image_demoted_until == "id2"
    assert "[image budget]" in messages[0]["content"][-1]["text"]
    assert captured["max_images"] == 100


def test_apply_budget_no_latch_leaves_state(monkeypatch):
    fake = SimpleNamespace(
        removed_images=1, removed_paths=["/a.png"], newly_retired_ids=["id1"],
    )
    monkeypatch.setattr(image_budget, "_apply_budget", lambda messages, **kw: fake)
    messages = [{"role": "user", "content": "hi"}]
    runner = _runner()

    image_budget.apply_budget(runner, messages, latch=False)

    assert getattr(runner, "_image_demoted_until", None) is None
    assert messages[0]["content"] == "hi"


def test_apply_budget_passes_explicit_demoted_ids(monkeypatch):
    fake = SimpleNamespace(removed_images=0, removed_paths=[], newly_retired_ids=[])
    seen = {}

    def fake_apply(messages, **kw):
        seen["demoted"] = kw["demoted_ids"]
        return fake

    monkeypatch.setattr(image_budget, "_apply_budget", fake_apply)
    runner = _runner()
    image_budget.apply_budget(runner, [], latch=False, demoted_ids={"id0"})
    assert seen["demoted"] == {"id0"}


def test_apply_budget_resolves_watermark_from_messages(monkeypatch):
    fake = SimpleNamespace(removed_images=0, removed_paths=[], newly_retired_ids=[])
    seen = {}

    def fake_apply(messages, **kw):
        seen["demoted"] = kw["demoted_ids"]
        return fake

    monkeypatch.setattr(image_budget, "_apply_budget", fake_apply)
    messages = [{"role": "user", "content": [{
        "type": "tool_result", "tool_use_id": "id0",
        "content": [{"type": "image", "source": {"type": "base64", "data": "AA"}}],
    }]}]
    runner = _runner(until="id0")
    image_budget.apply_budget(runner, messages, latch=False)
    assert seen["demoted"] == {"id0"}
