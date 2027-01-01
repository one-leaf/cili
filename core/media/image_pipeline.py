"""图片归一化与附件落盘工具。

从 ``core/media/image_view`` 与 ``core/media/image_budget`` 再导出视图与预算 API，
保持既有导入面；本模块负责编码归一化、用户图片与工具图片 sidecar 落盘。
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import mimetypes
import secrets
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .media_fetch import InboundMedia

from .image_budget import (
    ImageBudgetResult,
    ImageCarrier,
    IndexedImage,
    _base64_len,
    apply_image_budget,
    collect_image_carriers,
    image_dimensions_from_bytes,
    image_long_side_from_base64,
    project_images_for_request,
    sanitize_images_for_persistence,
)
from .image_view import (
    _MIME_EXTS,
    DEFAULT_JPEG_QUALITY,
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_DIMENSION,
    MAX_INLINE_BASE64_BYTES,
    _block_meta,
    _ext_for_mime,
    _merged_image_meta,
    _text_ref_block,
    _ui_image_block,
    build_history_view,
    collect_current_turn_image_keys,
    collect_image_keys,
    collect_inline_image_entries,
    image_key,
    image_ref_text,
    read_image_budget,
    ui_image_content,
)

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_JPEG_QUALITY",
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_DIMENSION",
    "MAX_INLINE_BASE64_BYTES",
    "ImageBudgetResult",
    "ImageCarrier",
    "IndexedImage",
    "_MIME_EXTS",
    "_base64_len",
    "_block_meta",
    "_ext_for_mime",
    "_merged_image_meta",
    "_text_ref_block",
    "_ui_image_block",
    "apply_image_budget",
    "build_history_view",
    "collect_current_turn_image_keys",
    "collect_image_carriers",
    "collect_image_keys",
    "collect_inline_image_entries",
    "ensure_user_image_meta",
    "image_dimensions_from_bytes",
    "image_key",
    "image_long_side_from_base64",
    "image_ref_text",
    "normalize_base64_image",
    "normalize_image_block",
    "normalize_image_bytes",
    "project_images_for_request",
    "read_image_base64",
    "read_image_budget",
    "sanitize_images_for_persistence",
    "save_image_payload",
    "ui_image_content",
    "write_tool_image_sidecar",
]

_MIME_ALIASES = {
    "image/jpg": "image/jpeg",
    "image/pjpeg": "image/jpeg",
}

# 各服务端都能直接内联的图片类型；其余（bmp/ico 等）必须转码后再发送
_INLINE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


def _canonical_mime(mime: str) -> str:
    base = (mime or "").split(";", 1)[0].strip().lower()
    return _MIME_ALIASES.get(base, base)


def _mime_for_format(fmt: str | None) -> str:
    if not fmt:
        return ""
    fmt = fmt.lower()
    if fmt in ("jpg", "jpeg"):
        return "image/jpeg"
    return f"image/{fmt}"


def normalize_image_bytes(
    data: bytes,
    media_type: str = "image/png",
    *,
    max_dimension: int = DEFAULT_MAX_DIMENSION,
    max_bytes: int = DEFAULT_MAX_BYTES,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
) -> tuple[bytes, str, int, int] | None:
    """应用 EXIF 方向、缩放、编码到目标体积。

    已满足「尺寸 ≤ max_dimension 且原始字节 ≤ max_bytes 且无 EXIF 旋转」的图片
    原样返回（不重编码，保住画质与格式）；否则缩放到上限并用质量阶梯压到
    ``max_bytes`` 以内。

    Returns ``(bytes, media_type, width, height)``；Pillow 不可用或解码失败返回 None。
    """
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    try:
        with Image.open(io.BytesIO(data)) as src:
            src_width, src_height = src.size
            orientation = src.getexif().get(0x0112, 1)
            detected_mime = _mime_for_format(src.format)
        source_mime = detected_mime or _canonical_mime(media_type) or "image/png"
        if (
            orientation in (None, 0, 1)
            and src_width <= max_dimension
            and src_height <= max_dimension
            and len(data) <= max_bytes
            and source_mime in _INLINE_MIME_TYPES
        ):
            return data, source_mime, src_width, src_height

        with Image.open(io.BytesIO(data)) as src:
            img = ImageOps.exif_transpose(src).copy()
        if img.width > max_dimension or img.height > max_dimension:
            img.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)

        has_alpha = img.mode in ("RGBA", "LA") or (
            img.mode == "P" and "transparency" in img.info
        )
        if has_alpha:
            img = img.convert("RGBA")
            png = _encode_png(img, max_bytes)
            if png is not None:
                return png, "image/png", img.width, img.height
            # PNG 太大：白底转 JPEG。
            flat = Image.new("RGB", img.size, (255, 255, 255))
            flat.paste(img, mask=img.getchannel("A"))
            img = flat
        elif img.mode not in ("RGB", "L"):
            img = img.convert("RGB")

        encoded = _encode_jpeg_ladder(img, max_bytes, jpeg_quality)
        if encoded is not None:
            return encoded, "image/jpeg", img.width, img.height

        # 质量阶梯仍不够：逐步缩小直到能装下。
        current = img
        while current.width > 1 or current.height > 1:
            current = current.resize(
                (max(1, int(current.width * 0.75)), max(1, int(current.height * 0.75))),
                Image.Resampling.LANCZOS,
            )
            encoded = _encode_jpeg_ladder(current, max_bytes, jpeg_quality)
            if encoded is not None:
                return encoded, "image/jpeg", current.width, current.height
        return None
    except Exception as e:
        logger.warning("[image_pipeline] normalize failed: %s", e)
        return None


def _encode_png(img, max_bytes: int) -> bytes | None:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    out = buf.getvalue()
    return out if len(out) <= max_bytes else None


def _encode_jpeg_ladder(img, max_bytes: int, quality: int) -> bytes | None:
    qualities = [quality, 75, 60, 40]
    for q in qualities:
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=q, optimize=True)
        out = buf.getvalue()
        if len(out) <= max_bytes:
            return out
    return None


def normalize_base64_image(
    data_b64: str,
    media_type: str = "image/png",
    *,
    max_dimension: int = DEFAULT_MAX_DIMENSION,
    max_bytes: int = DEFAULT_MAX_BYTES,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
) -> tuple[str, str, bytes, int | None, int | None] | None:
    """base64 → 归一化 → base64。

    Returns ``(base64, media_type, payload, width, height)``；
    解码失败或 Pillow 不可用返回 None。
    """
    try:
        raw = base64.b64decode(data_b64)
    except Exception:
        return None
    if not raw:
        return None
    normalized = normalize_image_bytes(
        raw, media_type, max_dimension=max_dimension, max_bytes=max_bytes,
        jpeg_quality=jpeg_quality,
    )
    if normalized is None:
        return None
    payload, mime, width, height = normalized
    return base64.b64encode(payload).decode("ascii"), mime, payload, width, height


def normalize_image_block(
    block: Any,
    *,
    max_dimension: int = DEFAULT_MAX_DIMENSION,
    max_bytes: int = DEFAULT_MAX_BYTES,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
) -> tuple[bytes, str, int | None, int | None] | None:
    """原地归一化 ImageBlock / dict 图片块，返回 ``(payload, mime, width, height)``。

    用于工具结果与请求投影：保证发往服务端的图片满足尺寸/体积上限。
    """
    source_fields = _extract_image_source(block)
    if source_fields is None:
        return None
    data_b64, media_type, is_object = source_fields
    normalized = normalize_base64_image(
        data_b64, media_type,
        max_dimension=max_dimension, max_bytes=max_bytes, jpeg_quality=jpeg_quality,
    )
    if normalized is None:
        return None
    b64, mime, payload, width, height = normalized
    if is_object:
        block.data = b64
        block.mime_type = mime
    else:
        block["source"] = {"type": "base64", "media_type": mime, "data": b64}
    return payload, mime, width, height


def _extract_image_source(block: Any) -> tuple[str, str, bool] | None:
    """提取图片块的 ``(data_b64, media_type, is_object)``；不支持的形态返回 None。"""
    if hasattr(block, "data"):
        return (
            str(getattr(block, "data", "") or ""),
            str(getattr(block, "mime_type", "") or "image/png"),
            True,
        )
    if isinstance(block, dict):
        source = block.get("source")
        if not isinstance(source, dict):
            return None
        return (
            str(source.get("data") or ""),
            str(source.get("media_type") or "image/png"),
            False,
        )
    return None


def _image_ref_meta(
    path: Path,
    workspace_dir: Path | None,
    media_type: str,
    digest: str,
    width: int | None,
    height: int | None,
) -> dict[str, Any]:
    rel = str(path)
    if workspace_dir is not None:
        try:
            rel = path.relative_to(workspace_dir).as_posix()
        except ValueError:
            rel = str(path)
    return {
        "path": rel,
        "media_type": media_type,
        "width": width,
        "height": height,
        "attachment_id": f"sha256:{digest}",
    }


def save_image_payload(
    payload: bytes,
    mime: str,
    uploads_dir: Path,
    *,
    workspace_dir: Path | None = None,
    prefix: str = "image",
    width: int | None = None,
    height: int | None = None,
) -> dict[str, Any]:
    """把（已归一化的）图片字节写入 uploads；返回 path/media_type/尺寸/attachment_id。"""
    digest = hashlib.sha256(payload).hexdigest()
    suffix = _ext_for_mime(mime)
    name = f"{prefix}_{time.time_ns()}_{digest[:8]}{suffix}"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    path = uploads_dir / name
    path.write_bytes(payload)
    return _image_ref_meta(path, workspace_dir, mime, digest, width, height)


def write_tool_image_sidecar(
    session_dir: Path,
    workspace_dir: Path | None,
    tool_use_id: str,
    image_index: int,
    block: Any,
    *,
    payload: bytes | None = None,
    mime: str | None = None,
    width: int | None = None,
    height: int | None = None,
) -> dict[str, Any] | None:
    """把工具结果中的 ImageBlock 写成 sidecar 文件并返回引用元数据。

    ``payload`` 已由调用方归一化时直接复用，避免二次解码/重编码。
    """
    if payload is None:
        source_fields = _extract_image_source(block)
        if source_fields is None:
            return None
        data_b64, media_type, _is_object = source_fields
        if not data_b64:
            return None
        try:
            raw = base64.b64decode(data_b64)
        except Exception:
            return None
        normalized = normalize_image_bytes(raw, media_type)
        if normalized is not None:
            payload, mime, width, height = normalized
        else:
            payload, mime, width, height = raw, media_type, None, None
    if not payload:
        return None
    mime = mime or "image/png"

    from core.session.session_format import expand_session_rel, safe_filename

    digest = hashlib.sha256(payload).hexdigest()
    suffix = _ext_for_mime(mime)
    safe_id = safe_filename(tool_use_id)
    attachments = session_dir / "attachments"
    attachments.mkdir(parents=True, exist_ok=True)
    path = attachments / f"{safe_id}-{image_index}{suffix}"
    path.write_bytes(payload)
    rel_path = f"attachments/{path.name}"
    expanded = expand_session_rel(session_dir, rel_path, workspace_dir=workspace_dir)
    return {
        "rel_path": rel_path,
        "path": expanded or rel_path,
        "media_type": mime,
        "width": width,
        "height": height,
        "attachment_id": f"sha256:{digest}",
    }


def ensure_user_image_meta(
    block: dict[str, Any],
    *,
    cwd: str | Path | None,
    turn_id: str = "",
    max_dimension: int = DEFAULT_MAX_DIMENSION,
    max_bytes: int = DEFAULT_MAX_BYTES,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
) -> dict[str, Any]:
    """补齐用户图片 block 的 id、turn_id、path，并把内联数据归一化。

    关键点：``source.data`` 必须替换为归一化后的 base64（≤4096px / 编码目标 2MiB），
    否则原始照片/截图会原样发给服务端导致 400。归一化只做一次（``_meta.normalized``）。
    ``path`` 缺失时把归一化结果写入 ``{cwd}/uploads``。
    """
    if not isinstance(block, dict) or block.get("type") != "image":
        return block
    meta = block.setdefault("_meta", {})
    if not block.get("id"):
        block["id"] = f"img_{secrets.token_hex(4)}"
    if turn_id:
        meta.setdefault("turn_id", turn_id)
    source = block.get("source")
    if not isinstance(source, dict):
        source = {}
        block["source"] = source
    media_type = str(source.get("media_type") or "image/png")
    meta.setdefault("media_type", media_type)

    data_b64 = source.get("data")
    payload: bytes | None = None
    if data_b64 and not meta.get("normalized"):
        normalized = normalize_base64_image(
            str(data_b64), media_type,
            max_dimension=max_dimension, max_bytes=max_bytes,
            jpeg_quality=jpeg_quality,
        )
        if normalized is not None:
            b64, mime, payload, width, height = normalized
            source["data"] = b64
            source["media_type"] = mime
            media_type = mime
            meta["media_type"] = mime
            if width is not None:
                meta["width"] = width
            if height is not None:
                meta["height"] = height
            meta["attachment_id"] = f"sha256:{hashlib.sha256(payload).hexdigest()}"
            meta["normalized"] = True

    if meta.get("path") or payload is None or not cwd:
        return block
    saved = save_image_payload(
        payload,
        media_type,
        Path(cwd) / "uploads",
        workspace_dir=Path(cwd),
        prefix="upload",
        width=meta.get("width"),
        height=meta.get("height"),
    )
    meta.update(saved)
    meta["normalized"] = True
    return block


def read_image_base64(
    item: "InboundMedia",
    *,
    max_dimension: int = DEFAULT_MAX_DIMENSION,
    max_bytes: int = DEFAULT_MAX_BYTES,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
) -> tuple[str, str, bool]:
    """读图片为 base64；返回 (data, mime, 是否完成归一化)。"""
    try:
        raw = Path(item.path).read_bytes()
    except OSError as e:
        logger.warning(f"[multimodal] 读取图片失败 {item.path}: {e}")
        return "", "", False
    mime = item.content_type or mimetypes.guess_type(item.filename)[0] or "image/png"
    normalized = normalize_image_bytes(
        raw, mime,
        max_dimension=max_dimension, max_bytes=max_bytes, jpeg_quality=jpeg_quality,
    )
    if normalized is not None:
        payload, mime, _, _ = normalized
        return base64.b64encode(payload).decode("ascii"), mime, True
    return base64.b64encode(raw).decode("ascii"), mime, False
