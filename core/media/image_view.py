"""图片块视图与引用文本：键、UI 视图、历史视图、引用化。

从 ``image_pipeline`` 拆出（定位/引用纯逻辑）。
"""

from __future__ import annotations

from typing import Any

_MIME_EXTS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/svg+xml": ".svg",
}

# 服务端硬限制（以 base64 字符串长度计）：单图 ≤5MB。
MAX_INLINE_BASE64_BYTES = 5 * 1024 * 1024
# DeepSeek 请求图目标（deepseek-harness）：
# - 单图编码目标 2 MiB（DEFAULT_REQUEST_IMAGE_MAX_BYTES）
# - 单请求 ≥15 张图时 provider 单边上限 4096px（REQUEST_IMAGE_MAX_DIMENSION）；
#   统一按 4096 归一化，保证图片数量变化不改变投影结果。
DEFAULT_MAX_DIMENSION = 4096
DEFAULT_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB（原始编码字节）
DEFAULT_JPEG_QUALITY = 85


def read_image_budget(config) -> tuple[int, int, int]:
    """读取 ``config.images`` 的 ``(max_dimension, target_bytes, jpeg_quality)``。"""
    images_cfg = getattr(config, "images", None)
    max_dimension = int(
        getattr(images_cfg, "max_dimension", DEFAULT_MAX_DIMENSION) or DEFAULT_MAX_DIMENSION
    )
    request_target = int(
        getattr(images_cfg, "request_image_max_bytes", DEFAULT_MAX_BYTES) or DEFAULT_MAX_BYTES
    )
    target_bytes = max(1, min(request_target, DEFAULT_MAX_BYTES))
    jpeg_quality = int(
        getattr(images_cfg, "jpeg_quality", DEFAULT_JPEG_QUALITY) or DEFAULT_JPEG_QUALITY
    )
    return max_dimension, target_bytes, jpeg_quality


def _ext_for_mime(mime: str) -> str:
    return _MIME_EXTS.get((mime or "").split(";", 1)[0].strip().lower(), ".img")


def _block_meta(block: dict[str, Any]) -> dict[str, Any]:
    meta = block.get("_meta")
    return dict(meta) if isinstance(meta, dict) else {}


def _merged_image_meta(
    block: dict[str, Any],
    parent_meta: dict[str, Any] | None = None,
    image_index: int | None = None,
) -> dict[str, Any]:
    """合并图片块的路径/类型/尺寸元数据（新 path 块 + 旧 _meta/image_refs 兼容）。"""
    meta = _block_meta(block)
    source = block.get("source") if isinstance(block.get("source"), dict) else {}
    if not meta.get("path"):
        path = ""
        if source.get("type") == "path" and source.get("path"):
            path = str(source.get("path") or "")
        elif block.get("path"):
            path = str(block.get("path") or "")
        if path:
            meta["path"] = path
    if not meta.get("media_type"):
        media_type = str(source.get("media_type") or block.get("media_type") or "")
        if media_type:
            meta["media_type"] = media_type
    for key in ("width", "height"):
        if meta.get(key) is None:
            value = block.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                meta[key] = value
    if parent_meta and image_index is not None:
        refs = parent_meta.get("image_refs") or []
        if isinstance(refs, list) and image_index < len(refs) and isinstance(refs[image_index], dict):
            # 旧格式 image_refs 兼容：块自身已有 path 时以块自身为准
            merged = dict(refs[image_index])
            merged.update({k: v for k, v in meta.items() if v not in (None, "")})
            meta = merged
        # 内嵌图片的回合归属挂在父 tool_result 上（image_refs 条目里没有）。
        # 不继承会让当前回合刚读的图片被 _should_reference 判成历史图、
        # 投影成引用文本 —— 模型看不到 read 返回的图。
        if not meta.get("turn_id") and parent_meta.get("turn_id"):
            meta["turn_id"] = parent_meta["turn_id"]
    return meta


def image_key(block: dict[str, Any], parent_meta: dict[str, Any] | None = None,
              image_index: int | None = None) -> str:
    """稳定图片 key：优先 path，其次 block id。"""
    meta = _merged_image_meta(block, parent_meta, image_index)
    return str(meta.get("path") or block.get("id") or "")


def image_ref_text(block_or_meta: dict[str, Any], parent_meta: dict[str, Any] | None = None,
                   image_index: int | None = None) -> str:
    """生成模型可见的图片引用文本。"""
    if "type" in block_or_meta or "source" in block_or_meta:
        meta = _merged_image_meta(block_or_meta, parent_meta, image_index)
    else:
        meta = dict(block_or_meta or {})
    path = str(meta.get("path") or "").strip()
    media_type = str(meta.get("media_type") or "").strip()
    width = meta.get("width")
    height = meta.get("height")
    if not path:
        return "[image ref unavailable: historical image has no saved path; ask the user to re-attach if needed]"
    dims = ""
    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        dims = f"; {width}x{height}"
    mt = f"; {media_type}" if media_type else ""
    return f'[image ref: {path}{mt}{dims}; use read("{path}") to view again]'


def _text_ref_block(block: dict[str, Any], parent_meta: dict[str, Any] | None = None,
                    image_index: int | None = None) -> dict[str, Any]:
    ref = image_ref_text(block, parent_meta, image_index)
    return {"type": "text", "id": block.get("id", ""), "text": ref}


def _ui_image_block(
    block: dict[str, Any],
    *,
    path_resolver: Any = None,
    parent_meta: dict[str, Any] | None = None,
    image_index: int | None = None,
) -> dict[str, Any]:
    """图片块 → UI 视图块：只留路径与类型，base64 不下发。

    路径优先取块 ``source.path``（新 path 形态）或旧 ``_meta.path``；只有新 path
    图片块的 ``source.path`` 是会话相对路径，经 ``path_resolver`` 展开为工作区
    相对路径给前端文件接口；旧 ``_meta.path`` / ``image_refs[].path`` 已是工作区
    相对路径，保持原样。老会话图片没有落盘路径时 path 为空，前端只显示占位。
    """
    meta = _merged_image_meta(block, parent_meta, image_index)
    source = block.get("source") if isinstance(block.get("source"), dict) else {}
    source_rel = str(source.get("path") or "") if source.get("type") == "path" else ""
    path = source_rel or str(meta.get("path") or "")
    if source_rel and callable(path_resolver):
        try:
            path = str(path_resolver(source_rel) or source_rel)
        except Exception:  # noqa: BLE001 —— 解析失败保留原值
            path = source_rel
    media_type = str(meta.get("media_type") or "")
    return {
        "type": "image",
        "id": block.get("id", ""),
        "source": {"type": "path" if path else "missing", "media_type": media_type},
        "_meta": {"path": path, "media_type": media_type},
    }


def ui_image_content(content: Any, *, path_resolver: Any = None) -> Any:
    """把消息 content 里的内联图片替换为路径视图；其它块原样返回。"""
    if not isinstance(content, list):
        return content
    new_blocks: list[Any] = []
    changed = False
    for block in content:
        if not isinstance(block, dict):
            new_blocks.append(block)
            continue
        if block.get("type") == "image":
            new_blocks.append(_ui_image_block(block, path_resolver=path_resolver))
            changed = True
            continue
        if block.get("type") == "tool_result" and isinstance(block.get("content"), list):
            parent_meta = _block_meta(block)
            nested: list[Any] = []
            nested_changed = False
            image_index = 0
            for sub in block["content"]:
                if isinstance(sub, dict) and sub.get("type") == "image":
                    inner = _ui_image_block(
                        sub, path_resolver=path_resolver,
                        parent_meta=parent_meta, image_index=image_index,
                    )
                    image_index += 1
                    nested.append(inner)
                    nested_changed = True
                else:
                    nested.append(sub)
            if nested_changed:
                new_blocks.append({**block, "content": nested})
                changed = True
                continue
        new_blocks.append(block)
    return new_blocks if changed else content


def build_history_view(
    messages: list[dict[str, Any]], *, path_resolver: Any = None,
) -> list[dict[str, Any]]:
    """UI 历史视图：内联 base64 / path 图片块替换为路径视图（磁盘文件保持原样）。

    默认图片策略之前写下的会话把图片 base64 直接内联在 jsonl 里，单个会话能到
    几十 MB；每次打开会话 / 回合结束重载都要把整段 base64 下发并重解码。
    这里只改下发给前端的视图，不重写用户数据。
    """
    out: list[dict[str, Any]] = []
    for msg in messages:
        content = msg.get("content")
        new_content = ui_image_content(content, path_resolver=path_resolver)
        out.append(msg if new_content is content else {**msg, "content": new_content})
    return out


def collect_image_keys(
    messages: list[dict[str, Any]], *, turn_id: str | None = None
) -> list[str]:
    """按出现顺序收集仍内联的图片稳定 key（path 优先，其次 block id）。

    ``turn_id`` 非空时只收该回合；``None`` 时收全部（80% 图片降级用）。
    顶层 image 块与 tool_result 内嵌图片统一计入；空 key 跳过。
    """
    keys: list[str] = []
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "image":
                meta = _block_meta(block)
                if turn_id is None or str(meta.get("turn_id") or "") == turn_id:
                    key = image_key(block)
                    if key:
                        keys.append(key)
                continue
            if block.get("type") != "tool_result":
                continue
            parent_meta = _block_meta(block)
            if turn_id is not None and str(parent_meta.get("turn_id") or "") != turn_id:
                continue
            nested = block.get("content")
            if not isinstance(nested, list):
                continue
            image_index = 0
            for sub in nested:
                if not isinstance(sub, dict) or sub.get("type") != "image":
                    continue
                key = image_key(sub, parent_meta, image_index)
                if key:
                    keys.append(key)
                image_index += 1
    return keys


def collect_inline_image_entries(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    """收集投影后仍内联发送的图片（key + 回合归属），供 context_usage 记录。"""
    entries: list[dict[str, str]] = []
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "image":
                key = image_key(block)
                if key:
                    meta = _block_meta(block)
                    entries.append({
                        "key": key,
                        "turn_id": str(meta.get("turn_id") or ""),
                    })
                continue
            if block.get("type") != "tool_result":
                continue
            parent_meta = _block_meta(block)
            nested = block.get("content")
            if not isinstance(nested, list):
                continue
            image_index = 0
            for sub in nested:
                if not isinstance(sub, dict) or sub.get("type") != "image":
                    continue
                key = image_key(sub, parent_meta, image_index)
                if key:
                    meta = _merged_image_meta(sub, parent_meta, image_index)
                    entries.append({
                        "key": key,
                        "turn_id": str(meta.get("turn_id") or ""),
                    })
                image_index += 1
    return entries


def collect_current_turn_image_keys(
    messages: list[dict[str, Any]], current_turn_id: str
) -> list[str]:
    """兼容旧名：只收集当前回合仍内联的图片 key。"""
    if not current_turn_id:
        return []
    return collect_image_keys(messages, turn_id=current_turn_id)
