"""图片管线测试：EXIF 方向、请求投影、持久化 sanitize、引用文本。"""

import copy
import io

import pytest

pytest.importorskip("PIL")

from PIL import Image

from core.media.image_pipeline import (
    apply_image_budget,
    ensure_user_image_meta,
    image_ref_text,
    normalize_image_bytes,
    project_images_for_request,
    sanitize_images_for_persistence,
)


def _oriented_jpeg(tmp_path, orientation: int) -> bytes:
    path = tmp_path / f"oriented-{orientation}.jpg"
    img = Image.new("RGB", (2, 1))
    img.putpixel((0, 0), (255, 0, 0))
    img.putpixel((1, 0), (0, 0, 255))
    exif = Image.Exif()
    exif[0x0112] = orientation
    img.save(path, format="JPEG", exif=exif, quality=100)
    return path.read_bytes()


@pytest.mark.parametrize("orientation,expected", [
    (1, (2, 1)),
    (3, (2, 1)),
    (6, (1, 2)),
    (8, (1, 2)),
])
def test_normalize_applies_exif_orientation(tmp_path, orientation, expected):
    raw = _oriented_jpeg(tmp_path, orientation)
    normalized = normalize_image_bytes(raw, "image/jpeg")
    assert normalized is not None
    payload, mime, width, height = normalized
    assert (width, height) == expected
    out = Image.open(io.BytesIO(payload))
    assert out.size == expected
    assert out.getexif().get(0x0112) in (None, 1)


def _image_block(turn_id: str, path: str, block_id: str | None = None) -> dict:
    return {
        "type": "image",
        "id": block_id or f"img_{turn_id}",
        "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"},
        "_meta": {"turn_id": turn_id, "path": path, "media_type": "image/png", "width": 10, "height": 20},
    }


def test_project_images_keeps_current_and_references_history():
    current = "turn_current"
    messages = [{
        "role": "user",
        "content": [
            _image_block(current, "uploads/current.png"),
            _image_block("turn_old", "uploads/old.png"),
        ],
    }]
    projected = project_images_for_request(messages, current)
    types = [b["type"] for b in projected[0]["content"]]
    assert types == ["image", "text"]
    assert "uploads/old.png" in projected[0]["content"][1]["text"]


def test_project_nested_tool_result_images():
    current = "turn_current"
    tool_result = {
        "type": "tool_result",
        "tool_use_id": "t1",
        "content": [
            {"type": "text", "text": "shot"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "BBBB"}},
        ],
        "_meta": {
            "turn_id": "turn_old",
            "image_refs": [{"path": "sessions/s/attachments/t1-0.png", "media_type": "image/png"}],
        },
    }
    messages = [{"role": "user", "content": [tool_result]}]
    projected = project_images_for_request(messages, current)
    subs = projected[0]["content"][0]["content"]
    assert [b["type"] for b in subs] == ["text", "text"]
    assert "sessions/s/attachments/t1-0.png" in subs[1]["text"]


def test_project_nested_tool_result_images_keeps_current_turn():
    """当前回合的 tool_result 图片必须保留 base64：回合归属挂在父块上，
    image_refs 条目里没有 turn_id，不继承会被误判成历史图投影成引用。"""
    current = "turn_current"
    tool_result = {
        "type": "tool_result",
        "tool_use_id": "t1",
        "content": [
            {"type": "text", "text": "shot"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "BBBB"}},
        ],
        "_meta": {
            "turn_id": current,
            "image_refs": [{"path": "sessions/s/attachments/t1-0.png", "media_type": "image/png"}],
        },
    }
    messages = [{"role": "user", "content": [tool_result]}]
    projected = project_images_for_request(messages, current)
    subs = projected[0]["content"][0]["content"]
    assert [b["type"] for b in subs] == ["text", "image"]
    assert subs[1]["source"]["data"] == "BBBB"


def test_sanitize_images_for_persistence_replaces_top_and_nested():
    top = _image_block("turn_current", "uploads/a.png")
    tool_result = {
        "type": "tool_result",
        "tool_use_id": "t1",
        "content": [
            {"type": "text", "text": "shot"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "BBBB"}},
        ],
        "_meta": {
            "turn_id": "turn_current",
            "image_refs": [{"path": "sessions/s/attachments/t1-0.png", "media_type": "image/png"}],
        },
    }
    sanitized = sanitize_images_for_persistence([top, tool_result])
    assert sanitized[0]["type"] == "text"
    assert sanitized[0]["id"] == top["id"]
    assert [b["type"] for b in sanitized[1]["content"]] == ["text", "text"]
    assert "sessions/s/attachments/t1-0.png" in sanitized[1]["content"][1]["text"]


def test_sanitize_images_for_persistence_keeps_path_image_blocks():
    """新格式 path 图片块无内联 base64，落盘/重写时必须原样保留。"""
    top = {
        "type": "image",
        "source": {"type": "path", "path": "attachments/top-0.png",
                   "media_type": "image/png"},
        "_meta": {"turn_id": "t1", "media_type": "image/png"},
    }
    nested_img = {
        "type": "image",
        "source": {"type": "path", "path": "attachments/t1-0.png",
                   "media_type": "image/png"},
        "_meta": {"media_type": "image/png", "width": 10, "height": 20},
    }
    tool_result = {
        "type": "tool_result", "tool_use_id": "t1",
        "content": [{"type": "text", "text": "shot"}, nested_img],
        "_meta": {"turn_id": "t1"},
    }
    sanitized = sanitize_images_for_persistence([top, tool_result])
    assert sanitized[0] == top
    assert sanitized[1]["content"][1] == nested_img
    assert sanitized[1]["content"][0]["text"] == "shot"


def test_image_ref_text_without_path_is_explicit():
    text = image_ref_text({"type": "image", "_meta": {}})
    assert "unavailable" in text


def _tool_result_block(turn_id: str, tool_use_id: str, *, width: int = 100,
                       height: int = 100, data: str = "AAAA") -> dict:
    return {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": [{
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": data},
        }],
        "_meta": {
            "turn_id": turn_id,
            "image_refs": [{
                "path": f"att/{tool_use_id}.png",
                "media_type": "image/png",
                "width": width,
                "height": height,
            }],
        },
    }


def test_apply_image_budget_retires_oldest_carriers_including_legacy_top_level():
    current = "turn_current"
    messages = [
        {"role": "user", "content": [
            _image_block(current, "uploads/u1.png", "u1"),
            _image_block(current, "uploads/u2.png", "u2"),
        ]},
        {"role": "user", "content": [
            _tool_result_block(current, f"c{i}") for i in range(6)
        ]},
    ]
    result = apply_image_budget(
        messages,
        max_images=6, hard_limit=100, max_bytes=10**9,
        eviction_batch=4, eviction_floor=3,
    )
    # 所有载体（含旧会话顶层用户图片块）同一序列从旧到新：u1/u2/c0 被退役
    assert result.removed_images == 3
    assert result.newly_retired_ids == ["u1", "u2", "c0"]
    subs = messages[1]["content"]
    assert subs[0]["content"][0]["type"] == "text"
    assert subs[1]["content"][0]["type"] == "image"
    assert all(block["type"] == "text" for block in messages[0]["content"])


def test_apply_image_budget_latched_carriers_not_counted_twice():
    current = "turn_current"
    messages = [{"role": "user", "content": [
        _tool_result_block(current, f"c{i}") for i in range(6)
    ]}]
    kwargs = dict(
        max_images=3, hard_limit=100, max_bytes=10**9,
        eviction_batch=4, eviction_floor=3,
    )
    first = apply_image_budget(messages, **kwargs)
    assert first.removed_images > 0
    latched = set(first.newly_retired_ids)

    second = apply_image_budget(messages, retired_ids=latched, **kwargs)
    assert second.removed_images == 0
    assert second.newly_retired_ids == []
    # 已 latched 的载体仍然是引用文本（静默替换）
    assert messages[0]["content"][0]["content"][0]["type"] == "text"


def test_apply_image_budget_conditional_limit_uses_hard_limit_when_all_small():
    current = "turn_current"
    messages = [{"role": "user", "content": [
        _tool_result_block(current, f"c{i}") for i in range(25)
    ]}]
    result = apply_image_budget(
        messages,
        max_images=100, hard_limit=100, max_bytes=10**9,
        eviction_batch=4, eviction_floor=3,
    )
    assert result.removed_images == 0

    # 任一张 >4096px → 严格上限 20，按 4 个载体步进退到 17 个
    oversized = [{"role": "user", "content": [
        _tool_result_block(current, f"d{i}", width=5000 if i == 0 else 100)
        for i in range(25)
    ]}]
    result2 = apply_image_budget(
        oversized,
        max_images=100, hard_limit=100, max_bytes=10**9,
        eviction_batch=4, eviction_floor=3,
    )
    assert result2.removed_images == 8


def test_apply_image_budget_byte_budget_retires_carriers():
    current = "turn_current"
    messages = [{"role": "user", "content": [
        _tool_result_block(current, f"c{i}", data="A" * 100) for i in range(4)
    ]}]
    result = apply_image_budget(
        messages,
        max_images=100, hard_limit=100, max_bytes=250,
        eviction_batch=4, eviction_floor=0,
    )
    assert result.removed_images == 2


def test_project_demotes_oversized_inline_image_even_in_current_turn():
    current = "turn_current"
    small = _image_block(current, "uploads/small.png")
    big = _image_block(current, "uploads/big.png")
    big["source"]["data"] = "A" * (5 * 1024 * 1024 + 1)
    messages = [{"role": "user", "content": [small, big]}]
    projected = project_images_for_request(messages, current)
    types = [b["type"] for b in projected[0]["content"]]
    assert types == ["image", "text"]
    assert "uploads/big.png" in projected[0]["content"][1]["text"]


def test_normalize_keeps_small_png_unchanged():
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (0, 128, 255)).save(buf, format="PNG")
    raw = buf.getvalue()
    normalized = normalize_image_bytes(raw, "image/png")
    assert normalized is not None
    payload, mime, width, height = normalized
    assert mime == "image/png"
    assert (width, height) == (16, 16)
    assert payload == raw  # 未超限不重编码


def test_normalize_downscales_large_image_to_4096px():
    raw_buf = io.BytesIO()
    Image.new("RGB", (5000, 3500), (200, 30, 30)).save(raw_buf, format="JPEG", quality=95)
    normalized = normalize_image_bytes(raw_buf.getvalue(), "image/jpeg")
    assert normalized is not None
    payload, mime, width, height = normalized
    assert max(width, height) <= 4096
    assert mime in ("image/jpeg", "image/png")
    assert Image.open(io.BytesIO(payload)).size == (width, height)


def test_ensure_user_image_meta_rewrites_source_with_normalized_data(tmp_path):
    import base64

    buf = io.BytesIO()
    Image.new("RGB", (5000, 3500), (10, 200, 10)).save(buf, format="JPEG", quality=95)
    block = {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/jpeg",
            "data": base64.b64encode(buf.getvalue()).decode(),
        },
    }
    ensure_user_image_meta(block, cwd=tmp_path)
    # 发给模型的 source 必须已被归一化（而不是原图）
    out = Image.open(io.BytesIO(base64.b64decode(block["source"]["data"])))
    assert max(out.size) <= 4096
    meta = block["_meta"]
    assert meta.get("normalized") is True
    assert meta.get("path")
    assert (tmp_path / "uploads").is_dir()


def _nested_image_session_like_messages():
    """构造「会话浅拷贝后」的请求消息：外层是副本，嵌套 content 列表共享。

    这正是 ConversationStore.get_valid_messages(strip_meta=False) 的产物形态。
    """
    source = [
        {"type": "text", "text": "shot"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "BBBB"}},
    ]
    original = {
        "type": "tool_result",
        "tool_use_id": "t1",
        "content": source,
        "_meta": {
            "turn_id": "turn_old",
            "image_refs": [{"path": "sessions/s/t1-0.png", "media_type": "image/png"}],
        },
    }
    # 模拟 get_valid_messages：外层 dict 复制、嵌套列表保持同一引用
    requested = dict(original)
    return source, original, [{"role": "user", "content": [requested]}]


def test_project_does_not_mutate_shared_nested_content():
    """回归：投影必须复制嵌套 content，不得就地改写会话本体。

    否则历史图片会被永久降级成引用文本，并在下一次 save 时落盘丢失。
    """
    source, original, messages = _nested_image_session_like_messages()

    project_images_for_request(messages, "turn_current")

    # 会话本体（共享的嵌套列表）保持不变
    assert [b["type"] for b in source] == ["text", "image"]
    assert original["content"] is source
    # 请求副本已投影
    assert [b["type"] for b in messages[0]["content"][0]["content"]] == ["text", "text"]


def test_project_force_reference_does_not_mutate_shared_nested_content():
    """force_reference=True（建议输入/摘要路径）同样不得改写会话本体。"""
    source, original, messages = _nested_image_session_like_messages()

    project_images_for_request(messages, "turn_current", force_reference=True)

    assert [b["type"] for b in source] == ["text", "image"]
    assert original["content"] is source


def test_project_mutation_does_not_reach_disk(tmp_path):
    """端到端：未落盘的消息被投影破坏后会随首次 save 写进 jsonl。

    注意 jsonl 是追加式：已落盘的行不会重写，所以必须用「尚未落盘」的消息
    才能暴露这个破坏（正常回合里本回合新产生的工具输出正是这种状态）。
    """
    from core.session.session import SessionStore
    from core.session_runner_runtime.conversation import ConversationStore

    store = SessionStore.create_new_session(tmp_path, "t")
    store.image_history_mode = "full"  # full 模式不做落盘 sanitize
    store.messages.append({
        "role": "assistant",
        "content": [{"type": "tool_call", "id": "t1", "name": "read", "arguments": "{}"}],
    })
    store.messages.append({
        "role": "user",
        "content": [{
            "type": "tool_result",
            "tool_use_id": "t1",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"},
                 "_meta": {"path": "x/y.png", "turn_id": "old"}},
            ],
        }],
        "_meta": {"turn_id": "old"},
    })
    # 故意不 save：模拟本回合刚执行完工具、图片还在内存

    conv = ConversationStore.__new__(ConversationStore)
    conv.messages = store.messages
    project_images_for_request(conv.get_messages_with_header(), "new", force_reference=True)
    store.save(force=True)  # 正常回合收尾的首次落盘

    txt = (store.session_dir / "messages.jsonl").read_text(encoding="utf-8")
    assert "QUJD" in txt, "投影破坏了未落盘消息，图片 base64 丢失"


def test_project_does_not_mutate_nested_image_block_meta():
    """回归：嵌套图片块本身也是共享对象，投影往里写 _meta 同样会污染会话本体。

    只复制外层 content 列表不够——`sub` 仍指向会话里的同一个 dict。
    """
    img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}}
    source = [{"type": "text", "text": "shot"}, img]
    original = {
        "type": "tool_result",
        "tool_use_id": "t1",
        "content": source,
        "_meta": {"turn_id": "old", "image_refs": [{"path": "s/x.png"}]},
    }
    session_messages = [{"role": "user", "content": [original]}]
    before = copy.deepcopy(session_messages)

    # 模拟 get_valid_messages：外层 dict 复制，嵌套共享
    requested = [{"role": "user", "content": [dict(original)]}]
    project_images_for_request(requested, "new-turn")

    assert before == session_messages, "嵌套图片块被投影写入了 _meta"


def test_project_preserves_existing_nested_image_meta():
    """已有 _meta 的嵌套图片块：会话本体不变，请求副本仍带原 _meta。"""
    img = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "QQ=="},
        "_meta": {"keep": "v"},
    }
    original = {
        "type": "tool_result",
        "tool_use_id": "t2",
        "content": [img],
        "_meta": {"turn_id": "old", "image_refs": [{"path": "s/y.png"}]},
    }
    session_messages = [{"role": "user", "content": [original]}]
    before = copy.deepcopy(session_messages)

    requested = [{"role": "user", "content": [dict(original)]}]
    project_images_for_request(requested, "new-turn")

    assert before == session_messages
