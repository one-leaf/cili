"""AI 快照与 ref 定位：使用 Playwright 原生 snapshot-for-AI。

不再自行解析 ARIA YAML 并分配 rN；Playwright 在 mode="ai" 下直接输出
``[ref=eN]``（iframe 内为 ``[ref=fNeM]``），并可用 ``aria-ref=...`` 选择器定位。
"""

from __future__ import annotations

import re

# 快照行里的 ref（用于提取元数据：role/name 仅展示，不参与定位）。
# ref 只认「属性区、行内文本冒号之前」的那一个；行内文本里出现的
# 字面量 [ref=...]（教程页常见）不能被当成真 ref。
_REF_LINE_RE = re.compile(
    r'^(\s*)-\s+(\w+)'
    r'(?:\s+"((?:[^"\\]|\\.)*)")?'
    r'((?:\s+\[[^\]]*\])*?)'
    r'\s+\[ref=([^\]\s]+)\]'
    r'((?:\s+\[[^\]]*\])*)'   # ref 之后仍可能有 cursor/box 等属性
    r'(?::.*)?$'
)
# 任意位置的 ref，用于统计/校验
_REF_RE = re.compile(r"\[ref=([^\]\s]+)\]")
# 模型可传入的 ref 形态：e12 / f1e2 / aria-ref=e12
_REF_INPUT_RE = re.compile(r"^(?:aria-ref=)?((?:f\d+)?e\d+)$")


def unescape_quoted(s: str) -> str:
    """反转义 aria_snapshot 引号 name 中的 \" 和 \\。"""
    return s.replace('\\"', '"').replace("\\\\", "\\")


def take_snapshot(page, *, depth: int | None = None, boxes: bool = False) -> str:
    """获取 Playwright 原生 AI 快照（含 ref 与 iframe 子树）。"""
    kwargs: dict = {"mode": "ai"}
    if depth is not None:
        kwargs["depth"] = depth
    if boxes:
        kwargs["boxes"] = True
    try:
        return page.aria_snapshot(**kwargs)
    except TypeError as exc:
        raise RuntimeError(
            "Playwright >= 1.62 is required for AI snapshots "
            "(aria_snapshot(mode='ai')). Upgrade playwright and retry."
        ) from exc


def split_snapshot(text: str) -> list[tuple[str, str]]:
    """拆成 (indent, line)，保持原有输出格式。"""
    return [
        (line[: len(line) - len(line.lstrip())], line)
        for line in text.splitlines()
        if line.strip()
    ]


def extract_ref_map(text: str) -> dict[str, dict]:
    """从 AI 快照提取 ref → {ref, role, name}。

    role/name 只用于工具输出展示和输入类型提示；定位始终走 ``aria-ref=``。
    """
    ref_map: dict[str, dict] = {}
    for line in text.splitlines():
        m = _REF_LINE_RE.match(line)
        if not m:
            continue
        _indent, role, name, _attrs, ref, _tail = m.groups()
        ref_map[ref] = {
            "ref": ref,
            "role": role,
            "name": unescape_quoted(name) if name else "",
        }
    return ref_map


def count_refs(text: str) -> int:
    return len(_REF_RE.findall(text))


def is_ref(value: str) -> bool:
    return bool(_REF_INPUT_RE.match((value or "").strip()))


def normalize_ref(value: str) -> str:
    """把 ``aria-ref=e12`` / ``e12`` 归一为 ``e12``；非法输入原样返回。"""
    m = _REF_INPUT_RE.match((value or "").strip())
    return m.group(1) if m else (value or "").strip()


def ref_locator(base, ref: str):
    """用 Playwright 维护的 aria-ref 定位元素；iframe 的 fNeM 也走 page 级。"""
    # Frame 有 .page；Page 没有。按类名判断，避免 MagicMock 自动生成的 .page
    # 属性把测试/调用方带偏。
    page = base.page if type(base).__name__ == "Frame" else base
    return page.locator(f"aria-ref={ref}")
