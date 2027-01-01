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


def _resolve_host(runner: Any) -> Any:
    host = getattr(runner, "host", None)
    return host if host is not None else runner


def _resolve_session(runner: Any) -> Any:
    session = getattr(runner, "session", None)
    if session is None:
        session = getattr(_resolve_host(runner), "session", None)
    return session


def get_image_watermark(runner: Any) -> str | None:
    """读取图片降级水位载体 id（新格式在 state.json；无会话宿主退回内存属性）。"""
    session = _resolve_session(runner)
    getter = getattr(session, "get_demoted_until", None) if session is not None else None
    if callable(getter):
        try:
            value = getter()
            return str(value) if value else None
        except Exception:  # noqa: BLE001 —— 会话替身异常时退回宿主属性
            pass
    host = _resolve_host(runner)
    value = getattr(host, "_image_demoted_until", None)
    return str(value) if value else None


def set_image_watermark(runner: Any, carrier_id: str | None) -> None:
    """推进/设置图片降级水位（新格式写 SessionStore state；无会话写宿主属性）。"""
    value = carrier_id if isinstance(carrier_id, str) and carrier_id else None
    session = _resolve_session(runner)
    setter = getattr(session, "set_demoted_until", None) if session is not None else None
    if callable(setter):
        try:
            setter(value)
            return
        except Exception:  # noqa: BLE001
            pass
    host = _resolve_host(runner)
    host._image_demoted_until = value


def demoted_carrier_ids(runner: Any, messages: list[dict] | None = None) -> set[str]:
    """当前水位前缀内的降级载体 id 集合。

    新格式由 SessionStore 按 messages.jsonl 原始文件序解析（含已压缩旧行）；
    无会话宿主按 messages（或宿主消息）顺序解析，水位 id 不在序列中视为无水位。
    """
    session = _resolve_session(runner)
    getter = getattr(session, "demoted_carriers", None) if session is not None else None
    if callable(getter):
        try:
            resolved = set(getter())
            if resolved:
                return resolved
        except Exception:  # noqa: BLE001
            pass
    until = get_image_watermark(runner)
    if not until:
        return set()
    from core.session.session_format import image_carrier_ids

    if messages is None:
        host = _resolve_host(runner)
        messages = getattr(host, "messages", None) or []
    order: list[str] = []
    for msg in messages:
        if isinstance(msg, dict):
            order.extend(image_carrier_ids(msg.get("content")))
    if until not in order:
        return set()
    return set(order[:order.index(until) + 1])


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
    carrier_id: str
    parent: dict[str, Any] | None  # 含图 tool_result 块；旧顶层图片块为 None
    images: list[IndexedImage]
    byte_size: int
    container: list[Any] | None = None  # 旧顶层图片块所在的消息 content 列表

    @property
    def tool_use_id(self) -> str:
        return self.carrier_id

    @property
    def block_count(self) -> int:
        return len(self.images)


@dataclass
class ImageBudgetResult:
    """一次请求投影中的退役结果。

    ``newly_retired_ids`` 只含本次新退役的载体（从旧到新）；水位推进到其中
    最后一个 id。已降级（水位前缀内）的载体只做静默替换，不重复计数/提示。
    """

    newly_retired_ids: list[str] = field(default_factory=list)
    removed_paths: list[str] = field(default_factory=list)
    removed_images: int = 0


def collect_image_carriers(
    messages: list[dict[str, Any]],
) -> list[ImageCarrier]:
    """按出现顺序收集图片载体（含图 tool_result + 旧顶层图片块）。

    顶层图片块（仅旧会话兼容）每块作为独立载体，id 取块 id/``_meta.id``/
    附件路径；含图 tool_result 以 ``tool_use_id`` 整组为一个载体。
    """
    carriers: list[ImageCarrier] = []
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block_idx, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "image":
                meta = _merged_image_meta(block)
                cid = str(
                    block.get("id") or meta.get("id") or meta.get("path")
                    or meta.get("attachment_id") or ""
                )
                if not cid:
                    continue
                carriers.append(ImageCarrier(
                    carrier_id=cid,
                    parent=None,
                    images=[IndexedImage(
                        index=block_idx, block=block, meta=meta,
                        byte_size=_base64_len(block),
                    )],
                    byte_size=_base64_len(block),
                    container=content,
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
                cid = str(
                    block.get("tool_use_id") or block.get("tool_call_id")
                    or parent_meta.get("id") or block.get("id") or ""
                )
                if not cid:
                    continue
                carriers.append(ImageCarrier(
                    carrier_id=cid,
                    parent=block,
                    images=images,
                    byte_size=sum(img.byte_size for img in images),
                ))
    return carriers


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


def _image_reference_block(
    block: dict[str, Any], meta: dict[str, Any],
) -> dict[str, Any]:
    """请求副本上的降级块：统一为图片引用文本（use read 可回看）。"""
    from .image_view import image_ref_text

    return {
        "type": "text",
        "id": block.get("id", ""),
        "text": image_ref_text(meta),
    }


def _retire_carrier(
    carrier: ImageCarrier,
    result: ImageBudgetResult,
    *,
    count: bool,
    factory=None,
) -> None:
    factory = factory or _image_reference_block
    replacements = [
        (img.index, factory(img.block, img.meta)) for img in carrier.images
    ]
    if carrier.parent is not None:
        nested = carrier.parent.get("content")
        if not isinstance(nested, list):
            return
        # 复制一份再改，避免共享会话消息里的嵌套 content 列表被就地改写
        nested = list(nested)
        carrier.parent["content"] = nested
        for idx, repl in replacements:
            if idx < len(nested):
                nested[idx] = repl
    elif carrier.container is not None:
        for idx, repl in replacements:
            if idx < len(carrier.container):
                carrier.container[idx] = repl
    if count:
        for img in carrier.images:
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
    demoted_ids: set[str] | None = None,
    retired_ids: set[str] | None = None,
) -> ImageBudgetResult:
    """按请求预算退役最旧的图片载体（所有载体同一序列，不再保留 reserved）。

    - 含图 tool_result 以 ``tool_use_id`` 整组为一个载体；旧会话顶层图片块每块
      一个载体。全部载体按出现顺序（从旧到新）参与数量/字节预算。
    - 已降级（``demoted_ids`` / 兼容 ``retired_ids``）的载体只做静默替换，
      不重复计数与提示。
    - 退役以载体为单位成批步进（``eviction_batch``），最新 ``eviction_floor``
      个载体保底；本次新退役的载体 id 按从旧到新写入 ``newly_retired_ids``。
    """
    carriers = collect_image_carriers(messages)
    result = ImageBudgetResult()
    latched = set(demoted_ids or ()) | set(retired_ids or ())

    active: list[ImageCarrier] = []
    for carrier in carriers:
        if carrier.carrier_id and carrier.carrier_id in latched:
            _retire_carrier(carrier, result, count=False)
        else:
            active.append(carrier)
    if not active:
        return result

    # 条件上限：所有图片都可测且 ≤4096px 时用 hard_limit，否则用严格 20
    many_image_safe = True
    for carrier in active:
        for img in carrier.images:
            side = _image_long_side(img.meta, img.block)
            if side is None or side > _MANY_IMAGE_DIMENSION_LIMIT:
                many_image_safe = False
                break
        if not many_image_safe:
            break

    limit = min(max_images, hard_limit) if many_image_safe else min(max_images, 20)

    newest = list(reversed(active))  # newest first
    total = len(newest)
    prefix_blocks = [0] * (total + 1)
    prefix_bytes = [0] * (total + 1)
    for i, carrier in enumerate(newest):
        prefix_blocks[i + 1] = prefix_blocks[i] + carrier.block_count
        prefix_bytes[i + 1] = prefix_bytes[i] + carrier.byte_size

    def fits(kept_count: int) -> bool:
        return (
            prefix_blocks[kept_count] <= limit
            and prefix_bytes[kept_count] <= max_bytes
        )

    if fits(total):
        return result

    floor = max(0, min(eviction_floor, total))
    window = max(k for k in range(total + 1) if fits(k))
    quantum = max(1, min(eviction_batch, max(1, window - floor)))
    retire = 0
    while retire < total:
        retire = min(retire + quantum, total)
        if fits(total - retire):
            break
    if retire <= 0:
        return result

    for carrier in active[:retire]:
        _retire_carrier(carrier, result, count=True)
        if carrier.carrier_id:
            result.newly_retired_ids.append(carrier.carrier_id)
    return result


def project_images_for_request(
    messages: list[dict[str, Any]],
    current_turn_id: str,
    *,
    force_reference: bool = False,
    demoted_paths: Iterable[str] | None = None,
    demoted_ids: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """把请求副本中的图片替换为引用文本（载体粒度统一降级）。

    触发（任一即整载体降级：含图 tool_result 整组图片一起变引用）：
    - ``force_reference``（摘要/交接）；
    - 载体在水位降级集合内（``demoted_ids``，兼容旧的 ``demoted_paths`` key）；
    - ``current_turn_id`` 非空且载体回合归属不是当前回合（历史图片）；
    - 载体任一张图 base64 超过服务端 5MB 单图上限。
    旧会话顶层图片块按块作为独立载体兼容参与。请求级数量/字节预算由
    :func:`apply_image_budget` 单独执行。

    **调用约定（重要）**：本函数原地改写传入的 ``messages``，调用方必须传
    *可安全改写的副本*。``tool_result`` 的嵌套 ``content`` 与其中图片块由本
    函数自行复制；但消息 ``content`` 列表及其顶层 block **不会被复制**——
    若它们与 ``SessionStore.messages`` 共享，改写会污染会话本体并随 save
    落盘。标准做法是经 ``ConversationStore.get_valid_messages(strip_meta=False)``
    取消息（它已逐层复制到顶部 block）。见
    ``test_project_does_not_mutate_shared_nested_content``。
    """
    demoted = set(demoted_ids or ()) | set(demoted_paths or ())
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            msg["content"] = _project_content(
                content, current_turn_id, force_reference, demoted
            )
    return messages


def _carrier_matches_demoted(
    demoted: set[str], carrier_id: str, block: dict[str, Any],
    meta: dict[str, Any],
) -> bool:
    if not demoted:
        return False
    if carrier_id and carrier_id in demoted:
        return True
    if str(meta.get("path") or "") in demoted:
        return True
    bid = str(block.get("id") or "")
    return bool(bid and bid in demoted)


def _should_reference(
    meta: dict[str, Any],
    block: dict[str, Any],
    current_turn_id: str,
    force_reference: bool,
    demoted: set[str],
    carrier_id: str = "",
) -> bool:
    if force_reference:
        return True
    if _carrier_matches_demoted(demoted, carrier_id, block, meta):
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
    for idx, block in enumerate(content):
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "image":
            meta = _merged_image_meta(block)
            carrier_id = str(block.get("id") or meta.get("id") or meta.get("path") or "")
            if _should_reference(
                meta, block, current_turn_id, force_reference, demoted, carrier_id,
            ):
                content[idx] = _text_ref_block(block)
        elif btype == "tool_result":
            parent_meta = _block_meta(block)
            nested = block.get("content")
            if not isinstance(nested, list):
                continue
            nested = list(nested)
            block["content"] = nested
            image_positions: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
            for sub_idx, sub in enumerate(nested):
                if not isinstance(sub, dict) or sub.get("type") != "image":
                    continue
                sub_meta = _merged_image_meta(sub, parent_meta, len(image_positions))
                sub = dict(sub)
                nested[sub_idx] = sub
                sub_meta_map = dict(sub_meta)
                sub["_meta"] = {
                    **(sub.get("_meta") or {}),
                    **{k: v for k, v in sub_meta_map.items() if k not in ("path", "turn_id")},
                }
                if "path" in sub_meta_map:
                    sub["_meta"]["path"] = sub_meta_map["path"]
                if "turn_id" in sub_meta_map:
                    sub["_meta"]["turn_id"] = sub_meta_map["turn_id"]
                image_positions.append((sub_idx, sub, sub_meta_map))
            if not image_positions:
                continue
            carrier_id = str(
                block.get("tool_use_id") or block.get("tool_call_id")
                or parent_meta.get("id") or block.get("id") or ""
            )
            demote_carrier = force_reference or _carrier_matches_demoted(
                demoted, carrier_id, block, parent_meta,
            )
            if not demote_carrier:
                if current_turn_id and str(parent_meta.get("turn_id") or "") != current_turn_id:
                    demote_carrier = True
            if not demote_carrier:
                for _sub_idx, sub, sub_meta in image_positions:
                    if _base64_len(sub) > MAX_INLINE_BASE64_BYTES:
                        demote_carrier = True
                        break
            if demote_carrier:
                for sub_idx, sub, sub_meta in image_positions:
                    nested[sub_idx] = {
                        "type": "text",
                        "id": sub.get("id", ""),
                        "text": _ref_text_from_meta(sub, sub_meta),
                    }
    return content


def _ref_text_from_meta(block: dict[str, Any], meta: dict[str, Any]) -> str:
    from .image_view import image_ref_text

    return image_ref_text(meta)


def _is_path_image_block(block: dict[str, Any]) -> bool:
    """已是会话相对 path 引用的图片块（无内联 base64），落盘时原样保留。"""
    source = block.get("source") if isinstance(block.get("source"), dict) else {}
    return source.get("type") == "path" and bool(source.get("path"))


def sanitize_images_for_persistence(content: Any) -> Any:
    """写 jsonl 前把内联图片块替换为引用文本；保留 block ``_meta`` 与 path 图片块。"""
    if not isinstance(content, list):
        return content
    out: list[Any] = []
    for block in content:
        if not isinstance(block, dict):
            out.append(block)
            continue
        btype = block.get("type")
        if btype == "image":
            if _is_path_image_block(block):
                out.append(block)
            else:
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
                        if _is_path_image_block(sub):
                            new_nested.append(sub)
                        else:
                            new_nested.append(_text_ref_block(sub, parent_meta, image_index))
                        image_index += 1
                    else:
                        new_nested.append(sub)
                out.append({**block, "content": new_nested})
                continue
        out.append(block)
    return out
