"""图片存储/回合边界回归：读图方向、jsonl 引用化、工具图 turn 过滤、sidecar。"""

import base64
import io
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("PIL")

from PIL import Image

from core.config import Config, ImageConfig
from core.media.image_pipeline import normalize_image_block, write_tool_image_sidecar
from core.media.image_read import read_image_file
from core.llm.types import ImageBlock, TextBlock
from core.session.session import SessionStore
from core.session_runner_runtime.executor import TurnExecutor


def _oriented_jpeg(path, orientation: int) -> None:
    img = Image.new("RGB", (2, 1))
    img.putpixel((0, 0), (255, 0, 0))
    img.putpixel((1, 0), (0, 0, 255))
    exif = Image.Exif()
    exif[0x0112] = orientation
    img.save(path, format="JPEG", exif=exif, quality=100)


def _png_bytes() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 0, 0)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


def test_read_image_applies_exif_orientation(tmp_path):
    path = tmp_path / "oriented.jpg"
    _oriented_jpeg(path, 6)
    result = read_image_file(str(path))
    images = [b for b in result.blocks if isinstance(b, ImageBlock)]
    assert len(images) == 1
    out = Image.open(io.BytesIO(base64.b64decode(images[0].data)))
    assert out.size == (1, 2)


def test_session_jsonl_keeps_path_image_blocks(tmp_path):
    """新格式 jsonl 里图片唯一形态是 path 引用块（不写 base64）。"""
    store = SessionStore("sess", tmp_path / "sessions")
    block = {
        "type": "image",
        "id": "img_1",
        "source": {"type": "path", "path": "attachments/a.png", "media_type": "image/png"},
        "width": 8,
        "height": 8,
        "_meta": {"turn_id": "turn_1"},
    }
    store.add_message("user", [block], meta={"turn_id": "turn_1"})
    store.save(force=True)

    jsonl = (store.session_dir / "messages.jsonl").read_text(encoding="utf-8")
    assert '"type": "path"' in jsonl
    assert "attachments/a.png" in jsonl
    assert '"base64"' not in jsonl
    assert not (store.session_dir / "index.json").exists()


def test_resolve_tool_results_backfills_path_images_and_projection_demotes_history(tmp_path):
    session_dir = tmp_path / "sessions" / "sess"
    attachments = session_dir / "attachments"
    attachments.mkdir(parents=True)
    raw = base64.b64decode(_png_bytes())
    (attachments / "t1-0.png").write_bytes(raw)
    (attachments / "t2-0.png").write_bytes(raw)

    messages = [
        {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": "t1",
            "content": [
                {"type": "text", "text": "shot"},
                {"type": "image", "source": {
                    "type": "path", "path": "attachments/t1-0.png",
                    "media_type": "image/png",
                }, "width": 8, "height": 8},
            ],
            "_meta": {"turn_id": "turn_current"},
        }]},
        {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": "t2",
            "content": [
                {"type": "text", "text": "old"},
                {"type": "image", "source": {
                    "type": "path", "path": "attachments/t2-0.png",
                    "media_type": "image/png",
                }, "width": 8, "height": 8},
            ],
            "_meta": {"turn_id": "turn_old"},
        }]},
    ]
    fake = SimpleNamespace(
        config=Config(images=ImageConfig(history_mode="current_turn")),
        messages=messages,
        current_turn_id="turn_current",
        session_dir=session_dir,
        cwd=str(tmp_path),
        model=SimpleNamespace(input=["text", "image"]),
    )
    fake._get_messages_with_header = lambda: messages
    fake._invalidate_message_cache = lambda: None

    executor = TurnExecutor(fake)
    resolved = executor._resolved_messages()
    current_subs = resolved[0]["content"][0]["content"]
    assert [b["type"] for b in current_subs] == ["text", "image"]
    assert base64.b64decode(current_subs[1]["source"]["data"]) == raw
    assert current_subs[1]["_meta"]["path"] == "sessions/sess/attachments/t1-0.png"

    projected = executor.build_projected_messages()
    p_current = projected[0]["content"][0]["content"]
    p_old = projected[1]["content"][0]["content"]
    assert p_current[1]["type"] == "image"
    assert [b["type"] for b in p_old] == ["text", "text"]
    assert "sessions/sess/attachments/t2-0.png" in p_old[1]["text"]


def test_tool_image_limit_replaces_excess_without_crashing(tmp_path):
    """工具返回多图且 output 非空时，超限图片转引用不能崩。

    回归：_execute_tool_impl 里一度局部 import TextBlock（遮蔽模块级导入），
    output 非空时该分支不执行，后面的限量分支引用 TextBlock 抛
    UnboundLocalError；紧随其后的 notes 又赋值只读 property result.output。
    """
    from core.tools.base import Tool
    from core.tools.result import ToolResult

    def _png(color) -> str:
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), color).save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode()

    class _DummyImageTool(Tool):
        name = "dummy_img"
        description = "returns two images"
        parameters = {"type": "object", "properties": {}}

        def execute(self, **kwargs):
            return ToolResult(blocks=[
                TextBlock(text="two shots"),
                ImageBlock(data=_png((255, 0, 0)), mime_type="image/png"),
                ImageBlock(data=_png((0, 0, 255)), mime_type="image/png"),
            ])

    session_dir = tmp_path / "sessions" / "sess"
    session_dir.mkdir(parents=True)
    sink = SimpleNamespace(on_tool_call=lambda *a: None, on_tool_result=lambda *a: None)
    fake = SimpleNamespace(
        tools=[_DummyImageTool()],
        session_dir=session_dir,
        cwd=str(tmp_path),
        sink=sink,
        config=Config(images=ImageConfig(max_images_per_tool_result=1)),
    )

    out = TurnExecutor(fake).execute_tool("dummy_img", {}, "t1")

    meta = out.get("_meta") or {}
    assert "image_refs" not in meta
    assert "output_path" not in meta
    content = out["content"]
    images = [b for b in content if b.get("type") == "image"]
    assert len(images) == 1  # 只内联 1 张，其余转引用
    assert images[0]["source"] == {
        "type": "path", "path": "attachments/t1-0.png", "media_type": "image/png",
    }
    assert (session_dir / "attachments" / "t1-0.png").exists()
    texts = [b.get("text", "") for b in content if b.get("type") == "text"]
    assert any("image omitted" in t for t in texts)
    assert not (session_dir / "t1.json").exists()


def test_write_tool_image_sidecar(tmp_path):
    session_dir = tmp_path / "sessions" / "sess"
    block = ImageBlock(data=_png_bytes(), mime_type="image/png")
    ref = write_tool_image_sidecar(session_dir, tmp_path, "t1", 0, block)
    assert ref is not None
    assert ref["path"].startswith("sessions/sess/attachments/")
    assert (tmp_path / ref["path"]).exists()


def test_normalize_image_block_downscales_before_send():
    """工具图必须在进请求前归一化：原图 >4096px 会被服务端拒绝。"""
    buf = io.BytesIO()
    Image.new("RGB", (5000, 3500), (0, 200, 0)).save(buf, format="JPEG", quality=95)
    block = ImageBlock(
        data=base64.b64encode(buf.getvalue()).decode(), mime_type="image/jpeg"
    )
    info = normalize_image_block(block)
    assert info is not None
    payload, mime, width, height = info
    assert max(width, height) <= 4096
    # 就地改写后的 data 与 sidecar payload 一致
    assert base64.b64decode(block.data) == payload
    assert block.mime_type == mime
    out = Image.open(io.BytesIO(payload))
    assert max(out.size) <= 4096
