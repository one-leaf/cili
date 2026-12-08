"""受管区与槽位写入：只改该改的行，标记外一行不动。"""

from __future__ import annotations

import os
import re

from .detect import PROJECT_INSTRUCTION_FILES
from .render import END_MARK, START_MARK

# ─── 受管区写入 ─────────────────────────────────────────────────────


# 槽位：模板里所有「（待补…）」形态，fill 只替换这些
_PENDING_RE = re.compile(r"（待补[^）]*）")

# 用户手写的文件（没有自动生成抬头）不做原地刷新，只询问
_WIZARD_HEADER_RE = re.compile(r"本文件由 cili (?:工作区向导)?生成")

# 旧模板里由脚本生成、新结构已不再如此写的小节：refresh 时整段替换。
# 「项目概况」也列在这里——旧模板把它写成静态段落，新结构改由受管区承载。
# 不含「约定 / 已知的坑」（只能由人或模型写，脚本永不触碰）与用户自加的小节。
_GENERATED_SECTION_TITLES = (
    "项目概况",
    "命令",
    "编码前先思考", "简单优先", "外科手术式修改", "目标驱动执行",
    "语言约束", "项目类型约束", "角色",
)


def _is_generated_title(title: str) -> bool:
    return any(title == t or title.startswith(t + "（") for t in _GENERATED_SECTION_TITLES)


def _split_generated_tail(content: str) -> tuple[str, str] | None:
    """拆出「生成器尾部小节」前的内容与其后的用户小节。

    没有命中返回 ``None``——不猜边界。只截掉**连续**的生成器小节：遇到用户
    自己的标题就停下，否则用户追加在文件末尾的小节会被一并删掉。
    """
    lines = content.split("\n")
    head_idx = None
    for i, line in enumerate(lines):
        if line.startswith("## ") and _is_generated_title(line[3:].strip()):
            head_idx = i
            break
    if head_idx is None:
        return None
    end_idx = len(lines)
    for i in range(head_idx + 1, len(lines)):
        if lines[i].startswith("## ") and not _is_generated_title(lines[i][3:].strip()):
            end_idx = i
            break
    return (
        "\n".join(lines[:head_idx]).rstrip("\n") + "\n",
        "\n".join(lines[end_idx:]).strip("\n"),
    )


def _read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def _write_text(path: str, text: str) -> None:
    """原子写：先写临时文件再替换，避免中途失败留下半截文件。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def instruction_file(cwd: str) -> str | None:
    """已存在的项目指令文件名（按优先级），没有返回 None。"""
    for name in PROJECT_INSTRUCTION_FILES:
        if os.path.isfile(os.path.join(cwd, name)):
            return name
    return None


def instruction_origin(content: str | None) -> str:
    """``wizard``（自动生成）/ ``user``（人工写）/ ``none``（不存在）。"""
    if content is None:
        return "none"
    return "wizard" if _WIZARD_HEADER_RE.search(content) else "user"


def apply_refresh(content: str, section: str, body: str) -> str:
    """把 ``section`` 受管区的内容替换成 ``body``；没有标记则在末尾追加。

    标记外一行不动。这是幂等的：同样的 body 连跑两次结果相同。
    """
    start = START_MARK.format(section=section)
    end = END_MARK.format(section=section)
    block = f"{start}\n{body.rstrip()}\n{end}"

    start_idx = content.find(start)
    if start_idx == -1:
        # 没有标记：不猜边界，只在末尾追加，避免误删原文
        return content.rstrip("\n") + "\n\n" + block + "\n"

    end_idx = content.find(end, start_idx)
    if end_idx == -1:
        # 只有 START 没有 END：视为损坏。在 START 处补成完整块，原 START 之后的
        # 内容整体移到块外——追加一个新块会留下两个 START，下次刷新从第一个
        # START 到追加的 END 之间的用户内容会被吃掉。
        rest = content[start_idx + len(start):].strip("\n")
        return content[:start_idx] + block + ("\n\n" + rest if rest else "") + "\n"

    end_idx += len(end)
    return content[:start_idx] + block + content[end_idx:]


def fill_slots(content: str, values: dict[str, str]) -> tuple[str, list[str], list[str]]:
    """按行替换「（待补）」槽位。

    ``values`` 形如 ``{"入口": "`src/main.py`"}``——命中「入口：（待补…）」那行时
    整行改写；没有对应 key 的槽位保持原样。

    返回 ``(新内容, 已填槽位, 仍是待补的槽位)``。
    """
    lines = content.split("\n")
    filled: list[str] = []
    still_pending: list[str] = []
    for i, line in enumerate(lines):
        if not _PENDING_RE.search(line):
            continue
        # 没写冒号的槽位（整行只有一个「（待补）」）没有可汇报的标签，
        # 用行号占位，避免把「（待补）」本身当成槽位名
        label = line.split("：", 1)[0].lstrip("- ").strip() if "：" in line else f"L{i + 1}"
        if label not in values:
            still_pending.append(label)
            continue
        # 保留行首缩进与 "- " 前缀，只替换冒号后到行尾的部分
        prefix_end = line.index("：") + 1 if "：" in line else len(line)
        lines[i] = line[:prefix_end] + " " + values[label]
        filled.append(label)
    return "\n".join(lines), filled, still_pending
