"""tool_result_images 提供者：工具结果图片的归一化、去重、单批上限、sidecar。

原实现是 TurnExecutor._execute_tool_impl 中段约 110 行（P2 第 4 步）。
这里用真实的 ImageBlock 构造结果，不 mock 底层 image_pipeline。
"""

from types import SimpleNamespace

import pytest

from core.media.image_pipeline import DEFAULT_MAX_BYTES
from core.llm import TextBlock
from core.llm.types import ImageBlock
from core.runtime.providers import tool_result_images as tool_output
from core.tools.result import ToolResult


def _runner(tmp_path, *, with_session_dir=True, **images_cfg):
    return SimpleNamespace(
        config=SimpleNamespace(images=SimpleNamespace(**images_cfg)),
        cwd=str(tmp_path),
        session_dir=str(tmp_path) if with_session_dir else None,
    )


def _png_bytes(size: int = 64) -> bytes:
    """最小合法 PNG（宽高各 1）。"""
    import base64

    data = (
        b"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDw"
        b"AEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    raw = base64.b64decode(data)
    return raw + b"\x00" * max(0, size - len(raw))


def _image_block(data: bytes) -> ImageBlock:
    import base64

    return ImageBlock(data=base64.b64encode(data).decode(), mime_type="image/png")


# ─── image_settings ─────────────────────────────────────────────────


def test_defaults():
    s = tool_output.image_settings(SimpleNamespace(config=None))
    assert s["max_dimension"] == 4096
    assert s["target_bytes"] == DEFAULT_MAX_BYTES
    assert s["jpeg_quality"] == 85
    assert s["per_result_limit"] == 8
    assert s["dedupe_enabled"] is True


def test_configured_values():
    s = tool_output.image_settings(_runner(".", max_dimension=512, jpeg_quality=70,
                                           max_images_per_tool_result=2,
                                           dedupe_inline_images=False))
    assert s["max_dimension"] == 512
    assert s["jpeg_quality"] == 70
    assert s["per_result_limit"] == 2
    assert s["dedupe_enabled"] is False


def test_target_bytes_capped_by_default():
    s = tool_output.image_settings(_runner(".", request_image_max_bytes=10 ** 9))
    assert s["target_bytes"] == DEFAULT_MAX_BYTES


# ─── process_result_images ──────────────────────────────────────────


def test_no_images_is_noop(tmp_path):
    runner = _runner(tmp_path)
    result = ToolResult("plain text")
    assert tool_output.process_result_images(
        runner, result, output_dir=tmp_path, tool_use_id="t1",
    ) == []
    assert result.output == "plain text"


def test_kept_images_produce_refs(tmp_path):
    runner = _runner(tmp_path)
    result = ToolResult("ok")
    result.blocks.append(_image_block(_png_bytes()))
    refs = tool_output.process_result_images(
        runner, result, output_dir=tmp_path, tool_use_id="t1",
    )
    assert len(refs) == 1
    assert refs[0]["index"] == 0
    assert refs[0]["rel_path"] == "attachments/t1-0.png"
    assert (tmp_path / "attachments" / "t1-0.png").exists()
    image = result.blocks[1]
    assert isinstance(image, ImageBlock)
    assert image.path == "attachments/t1-0.png"
    assert image.data == ""


def test_per_result_limit_omits_extras(tmp_path):
    runner = _runner(tmp_path, max_images_per_tool_result=1)
    result = ToolResult("ok")
    result.blocks.append(_image_block(_png_bytes()))
    result.blocks.append(_image_block(_png_bytes(128)))
    tool_output.process_result_images(
        runner, result, output_dir=tmp_path, tool_use_id="t1",
    )
    texts = [b.text for b in result.blocks if isinstance(b, TextBlock)]
    assert any("image omitted from this tool result" in t for t in texts)


def test_duplicate_image_in_same_turn_replaced(tmp_path):
    """同一内容已登记 → 第二张换成占位，不再挂图片。"""
    runner = _runner(tmp_path)
    png = _png_bytes()

    first = ToolResult("a")
    first.blocks.append(_image_block(png))
    tool_output.process_result_images(
        runner, first, output_dir=tmp_path, tool_use_id="t1",
    )

    second = ToolResult("b")
    second.blocks.append(_image_block(png))
    refs = tool_output.process_result_images(
        runner, second, output_dir=tmp_path, tool_use_id="t2",
    )
    assert refs == []
    texts = [b.text for b in second.blocks if isinstance(b, TextBlock)]
    assert any("already in context" in t for t in texts)


def test_retired_carrier_allows_reattach(tmp_path):
    """已退役的载体不算「还在上下文里」，可以重新挂图。"""
    runner = _runner(tmp_path)
    png = _png_bytes()

    first = ToolResult("a")
    first.blocks.append(_image_block(png))
    tool_output.process_result_images(
        runner, first, output_dir=tmp_path, tool_use_id="t1",
    )
    # 模拟水位把 t1 降级（执行器传 is_carrier_demoted 回调）
    second = ToolResult("b")
    second.blocks.append(_image_block(png))
    refs = tool_output.process_result_images(
        runner, second, output_dir=tmp_path, tool_use_id="t2",
        is_carrier_demoted=lambda cid: cid == "t1",
    )
    assert len(refs) == 1


def test_dedupe_disabled_keeps_both(tmp_path):
    runner = _runner(tmp_path, dedupe_inline_images=False)
    png = _png_bytes()

    for tool_id in ("t1", "t2"):
        result = ToolResult(tool_id)
        result.blocks.append(_image_block(png))
        refs = tool_output.process_result_images(
            runner, result, output_dir=tmp_path, tool_use_id=tool_id,
        )
        assert len(refs) == 1


def test_no_session_dir_skips_sidecar(tmp_path):
    runner = _runner(tmp_path, with_session_dir=False)
    result = ToolResult("ok")
    result.blocks.append(_image_block(_png_bytes()))
    refs = tool_output.process_result_images(
        runner, result, output_dir=None, tool_use_id="t1",
    )
    assert refs == []   # 没有会话目录就不写 sidecar，也没有 ref
    assert any(isinstance(b, ImageBlock) for b in result.blocks)



if __name__ == "__main__":
    pytest.main([__file__, "-v"])
