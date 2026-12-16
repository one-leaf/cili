"""请求级图片预算、投影与持久化 sanitize。

从 ``image_pipeline`` 拆出（图片预算/投影策略）。
"""

from __future__ import annotations

import base64
import logging
import struct
from dataclasses import dataclass, field
from typing import Any, Iterable

from .image_view import (
    DEFAULT_MAX_DIMENSION,
    MAX_INLINE_BASE64_BYTES,
    _block_meta,
    _merged_image_meta,
    _text_ref_block,
)

logger = logging.getLogger(__name__)


def _base64_len(block: dict[str, Any]) -> int:
    source = block.get("source")
    if not isinstance(source, dict):
        return 0
    data = source.get("data")
    return len(data) if isinstance(data, str) else 0


# ─── 请求级图片预算：含图 tool_result（carrier）成批退役 ──────────────

# DeepSeek：≥15 张图时 provider 单边上限 4096px
_MANY_IMAGE_DIMENSION_LIMIT = DEFAULT_MAX_DIMENSION
_DIMENSION_PROBE_CHARS = 32 * 1024
_JPEG_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
})


def image_dimensions_from_bytes(raw: bytes) -> tuple[int, int] | None:
    """PNG/JPEG 头部尺寸；读不出返回 None（不整图解码）。"""
    if raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) >= 24:
        width, height = struct.unpack(">II", raw[16:24])
        return int(width), int(height)
    if raw.startswith(b"\xff\xd8") and len(raw) > 4:
        i = 2
        while i + 9 < len(raw):
            if raw[i] != 0xFF:
                i += 1
                continue
            marker, i = raw[i + 1], i + 2
            while marker == 0xFF and i < len(raw):
                marker, i = raw[i], i + 1
            if marker in {0xD8, 0xD9}:
                continue
            if marker == 0xDA or i + 2 > len(raw):
                break
            segment_len = int.from_bytes(raw[i:i + 2], "big")
            if segment_len < 2 or i + segment_len > len(raw):
                break
            if marker in _JPEG_SOF_MARKERS and segment_len >= 7:
                return (
                    int.from_bytes(raw[i + 5:i + 7], "big"),
                    int.from_bytes(raw[i + 3:i + 5], "big"),
                )
            i += segment_len
    return None


def image_long_side_from_base64(data_b64: str) -> int | None:
    """只解码 base64 前缀读图片头，返回长边；不可测返回 None。"""
    if not data_b64:
        return None
    prefix = data_b64[:_DIMENSION_PROBE_CHARS]
    prefix = prefix[: len(prefix) - (len(prefix) % 4)]
    if not prefix:
        return None
    try:
        raw = base64.b64decode(prefix, validate=False)
    except Exception:
        return None
    dims = image_dimensions_from_bytes(raw)
    return max(dims) if dims is not None else None


@dataclass
class IndexedImage:
    index: int  # 在 tool_result content 列表中的位置
    block: dict[str, Any]
    meta: dict[str, Any]
    byte_size: int


@dataclass
class ImageCarrier:
    tool_use_id: str
    parent: dict[str, Any]  # tool_result 块
    images: list[IndexedImage]
    byte_size: int

    @property
    def block_count(self) -> int:
        return len(self.images)


@dataclass
class ImageBudgetResult:
    """一次请求投影中的退役结果。

    ``newly_retired_ids`` 只含本次新退役的载体；已 latched 的载体只做静默替换，
    不重复计数、不重复提示。
    """

    newly_retired_ids: list[str] = field(default_factory=list)
    removed_paths: list[str] = field(default_factory=list)
    removed_images: int = 0


def collect_image_carriers(
    messages: list[dict[str, Any]],
) -> tuple[list[IndexedImage], list[ImageCarrier]]:
    """收集用户上传图（reserved）与含图 tool_result（carrier，按出现顺序）。"""
    reserved: list[IndexedImage] = []
    carriers: list[ImageCarrier] = []
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "image":
                reserved.append(IndexedImage(
                    index=-1, block=block, meta=_block_meta(block),
                    byte_size=_base64_len(block),
                ))
                continue
            if btype != "tool_result":
                continue
            nested = block.get("content")
            if not isinstance(nested, list):
                continue
            parent_meta = _block_meta(block)
            images: list[IndexedImage] = []
            for idx, sub in enumerate(nested):
                if not isinstance(sub, dict) or sub.get("type") != "image":
                    continue
                meta = _merged_image_meta(sub, parent_meta, len(images))
                images.append(IndexedImage(
                    index=idx, block=sub, meta=meta, byte_size=_base64_len(sub),
                ))
            if images:
                carriers.append(ImageCarrier(
                    tool_use_id=str(
                        block.get("tool_use_id") or block.get("tool_call_id") or ""
                    ),
                    parent=block,
                    images=images,
                    byte_size=sum(img.byte_size for img in images),
                ))
    return reserved, carriers


def _image_long_side(meta: dict[str, Any], block: dict[str, Any]) -> int | None:
    width, height = meta.get("width"), meta.get("height")
    if (
        isinstance(width, int) and isinstance(height, int)
        and width > 0 and height > 0
    ):
        return max(width, height)
    source = block.get("source")
    data = source.get("data") if isinstance(source, dict) else None
    if not isinstance(data, str) or not data:
        return None
    return image_long_side_from_base64(data)


def _image_removed_block(block: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    path = str(meta.get("path") or "").strip()
    if path:
        text = (
            f'[image removed to save context: {path}; '
            f'use read("{path}") to view again]'
        )
    else:
        text = "[image removed to save context]"
    return {"type": "text", "id": block.get("id", ""), "text": text}


def _retire_carrier(
    carrier: ImageCarrier,
    result: ImageBudgetResult,
    *,
    count: bool,
) -> None:
    nested = carrier.parent.get("content")
    if not isinstance(nested, list):
        return
    # 复制一份再改，避免共享会话消息里的嵌套 content 列表被就地改写
    nested = list(nested)
    carrier.parent["content"] = nested
    for img in carrier.images:
        if img.index < len(nested):
            nested[img.index] = _image_removed_block(img.block, img.meta)
        if count:
            result.removed_images += 1
            path = str(img.meta.get("path") or "").strip()
            if path:
                result.removed_paths.append(path)


def apply_image_budget(
    messages: list[dict[str, Any]],
    *,
    max_images: int,
    hard_limit: int,
    max_bytes: int,
    eviction_batch: int = 4,
    eviction_floor: int = 3,
    retired_ids: set[str] | None = None,
) -> ImageBudgetResult:
    """按请求预算退役最旧的含图 tool_result（carrier）。

    - 用户上传图（reserved）计入上限与字节预算，但永不退役。
    - 退役以 carrier 为单位，成批步进（``eviction_batch``），最新
      ``eviction_floor`` 个载体保底。
    - ``retired_ids`` 为已 latched 的 tool_use_id：只静默替换，不重复计数。
    """
    reserved, carriers = collect_image_carriers(messages)
    result = ImageBudgetResult()
    latched = set(retired_ids or ())

    for carrier in carriers:
        if carrier.tool_use_id and carrier.tool_use_id in latched:
            _retire_carrier(carrier, result, count=False)

    active = [
        c for c in carriers
        if not (c.tool_use_id and c.tool_use_id in latched)
    ]
    if not active:
        return result

    # 条件上限：所有图片都可测且 ≤4096px 时用 hard_limit，否则用严格 20
    many_image_safe = True
    for img in reserved:
        side = _image_long_side(img.meta, img.block)
        if side is None or side > _MANY_IMAGE_DIMENSION_LIMIT:
            many_image_safe = False
            break
    if many_image_safe:
        for carrier in active:
            for img in carrier.images:
                side = _image_long_side(img.meta, img.block)
                if side is None or side > _MANY_IMAGE_DIMENSION_LIMIT:
                    many_image_safe = False
                    break
            if not many_image_safe:
                break

    limit = min(max_images, hard_limit) if many_image_safe else min(max_images, 20)
    reserved_blocks = len(reserved)
    reserved_bytes = sum(img.byte_size for img in reserved)

    newest = list(reversed(active))  # newest first
    total = len(newest)
    prefix_blocks = [0] * (total + 1)
    prefix_bytes = [0] * (total + 1)
    for i, carrier in enumerate(newest):
        prefix_blocks[i + 1] = prefix_blocks[i] + carrier.block_count
        prefix_bytes[i + 1] = prefix_bytes[i] + carrier.byte_size

    def fits(kept_count: int) -> bool:
        return (
            reserved_blocks + prefix_blocks[kept_count] <= limit
            and reserved_bytes + prefix_bytes[kept_count] <= max_bytes
        )

    if fits(total):
        return result

    floor = max(0, min(eviction_floor, total))
    quantum = max(1, eviction_batch)
    retire = 0
    if not fits(0):
        # reserved 自己就超限：退役无法修复，尽量保留 floor 个最新载体
        if reserved_bytes + prefix_bytes[floor] <= max_bytes:
            excess = total - floor
            retire = excess - excess % quantum
        else:
            retire = total
    else:
        window = max(k for k in range(total + 1) if fits(k))
        quantum = max(1, min(eviction_batch, max(1, window - floor)))
        while retire < total:
            retire = min(retire + quantum, total)
            if fits(total - retire):
                break

    if retire <= 0:
        return result

    for carrier in newest[total - retire:]:
        _retire_carrier(carrier, result, count=True)
        if carrier.tool_use_id:
            result.newly_retired_ids.append(carrier.tool_use_id)
    return result


def project_images_for_request(
    messages: list[dict[str, Any]],
    current_turn_id: str,
    *,
    force_reference: bool = False,
    demoted_paths: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """把请求副本中的历史图片替换为引用文本。

    当前回合的图片保留 base64；``force_reference`` 时全部替换。
    ``demoted_paths`` 用于 3MB/413 时按 path/id 降级当前回合图片。
    单图 base64 超过服务端上限的图片无条件降级（即使仍属当前回合）。
    请求级数量/字节预算由 :func:`apply_image_budget` 单独执行。

    **调用约定（重要）**：本函数原地改写传入的 ``messages``，调用方必须传
    *可安全改写的副本*。``tool_result`` 的嵌套 ``content`` 与其中图片块由本
    函数自行复制；但消息 ``content`` 列表及其顶层 block **不会被复制**——
    若它们与 ``SessionStore.messages`` 共享，改写会污染会话本体并随 save
    落盘。标准做法是经 ``ConversationStore.get_valid_messages(strip_meta=False)``
    取消息（它已逐层复制到顶部 block）。见
    ``test_project_does_not_mutate_shared_nested_content``。
    """
    demoted = set(demoted_paths or ())
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            msg["content"] = _project_content(
                content, current_turn_id, force_reference, demoted
            )
    return messages


def _should_reference(
    meta: dict[str, Any],
    block: dict[str, Any],
    current_turn_id: str,
    force_reference: bool,
    demoted: set[str],
) -> bool:
    key = str(meta.get("path") or block.get("id") or "")
    if force_reference or key in demoted:
        return True
    # 单图 base64 超过服务端 5MB 上限：内联必然 400，无条件降级为引用。
    if _base64_len(block) > MAX_INLINE_BASE64_BYTES:
        return True
    if current_turn_id and str(meta.get("turn_id") or "") != current_turn_id:
        return True
    return False


def _project_content(
    content: list[Any],
    current_turn_id: str,
    force_reference: bool,
    demoted: set[str],
) -> list[Any]:
    image_index = 0
    for idx, block in enumerate(content):
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "image":
            meta = _merged_image_meta(block)
            if _should_reference(meta, block, current_turn_id, force_reference, demoted):
                content[idx] = _text_ref_block(block)
            image_index += 1
        elif btype == "tool_result":
            parent_meta = _block_meta(block)
            nested = block.get("content")
            if not isinstance(nested, list):
                continue
            # 复制一份再改：调用方传进来的 dict 来自 get_valid_messages 的浅拷贝，
            # 外层 block 是副本但嵌套 content 列表仍与 SessionStore.messages 共享。
            # 就地改写会污染会话本体（历史图片被永久降级成引用文本），
            # 且在下一次 save 时落盘。与 _retire_carrier 同一防护。
            nested = list(nested)
            block["content"] = nested
            nested_image_index = 0
            for sub_idx, sub in enumerate(nested):
                if not isinstance(sub, dict):
                    continue
                if sub.get("type") != "image":
                    continue
                sub_meta = _merged_image_meta(sub, parent_meta, nested_image_index)
                # 图片块本身也是共享对象，下面要往它的 _meta 里写路径/Turn，
                # 先复制一层，否则照样污染会话本体。
                sub = dict(sub)
                nested[sub_idx] = sub
                # 把 path 等元数据挂到图片块，供预算/降级使用。
                sub["_meta"] = {
                    **(sub.get("_meta") or {}),
                    **{k: v for k, v in sub_meta.items() if k not in ("path", "turn_id")},
                }
                if "path" in sub_meta:
                    sub["_meta"]["path"] = sub_meta["path"]
                if "turn_id" in sub_meta:
                    sub["_meta"]["turn_id"] = sub_meta["turn_id"]
                if _should_reference(sub_meta, sub, current_turn_id, force_reference, demoted):
                    nested[sub_idx] = _text_ref_block(sub, parent_meta, nested_image_index)
                nested_image_index += 1
            image_index += nested_image_index
    return content


def sanitize_images_for_persistence(content: Any) -> Any:
    """写 jsonl 前把图片块替换为引用文本；保留 block ``_meta``。"""
    if not isinstance(content, list):
        return content
    out: list[Any] = []
    for block in content:
        if not isinstance(block, dict):
            out.append(block)
            continue
        btype = block.get("type")
        if btype == "image":
            out.append(_text_ref_block(block))
            continue
        if btype == "tool_result":
            parent_meta = _block_meta(block)
            nested = block.get("content")
            if isinstance(nested, list):
                new_nested: list[Any] = []
                image_index = 0
                for sub in nested:
                    if isinstance(sub, dict) and sub.get("type") == "image":
                        new_nested.append(_text_ref_block(sub, parent_meta, image_index))
                        image_index += 1
                    else:
                        new_nested.append(sub)
                out.append({**block, "content": new_nested})
                continue
        out.append(block)
    return out
