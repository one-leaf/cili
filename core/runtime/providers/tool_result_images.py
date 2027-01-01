"""工具结果里的图片整形：归一化、重读去重、单批上限、sidecar 落盘。

原实现是 ``TurnExecutor._execute_tool_impl`` 中段约 110 行（P2 第 4 步）。
这一段只操作 ``result.blocks``，不碰输出文件与 meta 组装，边界很干净。

**留在 executor 的部分**：输出文件路径、流式工具 on_output 接线、外部文件
落盘与孤儿清理——它们依赖 ``tool.output_file`` 实例属性与 ``_tool_flag``，
是工具执行框架本身，不是「结果整形」。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from core.kernel.turn_context import as_turn_context
from core.llm import TextBlock
from core.llm.types import ImageBlock
from core.media.image_pipeline import (
    normalize_image_block,
    read_image_budget,
    write_tool_image_sidecar,
)


def image_settings(runner) -> dict:
    """读取 ``setting.json -> images`` 里与工具结果相关的参数。"""
    runner = as_turn_context(runner)
    cfg = getattr(runner.config, "images", None)
    max_dimension, target_bytes, jpeg_quality = read_image_budget(runner.config)
    return {
        "max_dimension": max_dimension,
        # DeepSeek 单图编码目标 2 MiB；不允许超过 image_pipeline 的默认目标
        "target_bytes": target_bytes,
        "jpeg_quality": jpeg_quality,
        "per_result_limit": max(
            1, int(getattr(cfg, "max_images_per_tool_result", 8) or 8)
        ),
        "dedupe_enabled": bool(getattr(cfg, "dedupe_inline_images", True)),
    }


def process_result_images(
    runner,
    result,
    *,
    output_dir=None,
    tool_use_id: str,
    session_dir=None,
    is_carrier_demoted=None,
) -> list[dict]:
    """就地整形工具结果里的图片块，返回本结果保留图片的引用列表。

    依次做四件事，都属于「同一次工具结果」的范围：

    1. **归一化**：read/PDF 渲染等可能返回原始分辨率与体积，就地改写，
       否则写进 .json 的原图会在下一轮请求里原样发给服务端（多图/大图 400）。
    2. **重读去重**：同一内容本回合已内联且载体未降级 → 换成文字占位。
    3. **单批上限**：保留前 N 张，其余写 sidecar 后转引用。
    4. **登记索引**：把保留的图片摘要写进 ``_turn_image_index``，供下轮去重。

    sidecar 固定落 ``{session_dir}/attachments/``（不再写 cache/tool_output
    或多模态 .json）；保留图片的 ``path``/宽高挂到 ``ImageBlock`` 自身，落盘
    由 executor 序列化为 path 图片块。
    """
    runner = as_turn_context(runner)
    settings = image_settings(runner)
    if not any(isinstance(block, ImageBlock) for block in result.blocks):
        return []
    if session_dir is None:
        session_dir = getattr(runner, "session_dir", None)
        if session_dir is None:
            session_dir = getattr(getattr(runner, "host", None), "session_dir", None)

    normalized: dict[int, tuple[bytes, str, int | None, int | None]] = {}
    digests: dict[int, str] = {}
    for block_idx, block in enumerate(result.blocks):
        if not isinstance(block, ImageBlock):
            continue
        info = normalize_image_block(
            block,
            max_dimension=settings["max_dimension"],
            max_bytes=settings["target_bytes"],
            jpeg_quality=settings["jpeg_quality"],
        )
        if info is not None:
            normalized[block_idx] = info
            digests[block_idx] = hashlib.sha256(info[0]).hexdigest()

    notes: list[str] = []
    image_index_map = runner.turn_image_index

    def _carrier_demoted(carrier_id: str) -> bool:
        if is_carrier_demoted is not None:
            try:
                return bool(is_carrier_demoted(carrier_id))
            except Exception:  # noqa: BLE001 —— 判定失败按未降级处理
                return False
        session = getattr(runner, "session", None)
        if session is None:
            session = getattr(getattr(runner, "host", None), "session", None)
        getter = getattr(session, "demoted_carriers", None) if session is not None else None
        if callable(getter):
            try:
                return carrier_id in getter()
            except Exception:  # noqa: BLE001
                return False
        return False

    if settings["dedupe_enabled"] and isinstance(image_index_map, dict):
        for block_idx, block in enumerate(result.blocks):
            if not isinstance(block, ImageBlock):
                continue
            digest = digests.get(block_idx)
            if not digest:
                continue
            existing = image_index_map.get(digest)
            if existing and not _carrier_demoted(str(existing)):
                result.blocks[block_idx] = TextBlock(
                    text="[image already in context; identical image not re-attached]"
                )
                normalized.pop(block_idx, None)
                digests.pop(block_idx, None)
                notes.append("[image already in context]")

    image_blocks = [
        idx for idx, block in enumerate(result.blocks) if isinstance(block, ImageBlock)
    ]
    image_refs: list[dict] = []
    kept: set[int] = set()
    limit = settings["per_result_limit"]
    for image_index, block_idx in enumerate(image_blocks):
        block = result.blocks[block_idx]
        info = normalized.get(block_idx)
        ref = None
        if session_dir is not None:
            ref = write_tool_image_sidecar(
                Path(session_dir),
                Path(runner.cwd),
                tool_use_id,
                image_index,
                block,
                payload=info[0] if info else None,
                mime=info[1] if info else None,
                width=info[2] if info else None,
                height=info[3] if info else None,
            )
        if image_index < limit:
            kept.add(block_idx)
            if ref:
                block.path = str(ref["rel_path"])
                block.mime_type = str(ref["media_type"])
                block.width = ref.get("width")
                block.height = ref.get("height")
                block.data = ""
                image_refs.append({"index": len(image_refs), **ref})
            continue
        path = ref["path"] if ref else ""
        text = (
            f'[image omitted from this tool result: {path}; use read("{path}") to view]'
            if path else "[image omitted from this tool result]"
        )
        result.blocks[block_idx] = TextBlock(text=text)
        notes.append(text)

    if settings["dedupe_enabled"]:
        if not isinstance(image_index_map, dict):
            image_index_map = {}
            runner.turn_image_index = image_index_map
        for block_idx in kept:
            digest = digests.get(block_idx)
            if digest:
                image_index_map[digest] = tool_use_id

    if notes:
        # output 是只读 property（由 blocks 推导），只能追加块，不能赋值。
        result.blocks.append(TextBlock(text="\n".join(notes)))

    return image_refs

