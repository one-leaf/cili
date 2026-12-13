"""项目指引文件盘点：只读，输出 JSON，不改任何文件。

用法：
    python inspect_agents.py <cwd>
    python inspect_agents.py <cwd> --uuid <workspace_uuid>

脚本名不能叫 inspect.py：会遮蔽标准库 inspect，导致任何 import logging 的链条崩掉。

判定/抽取逻辑全在 ``core.project_instructions`` 包；这里只做参数解析与 JSON 包装。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 独立脚本运行（cwd 可能是工作区）：把项目根加入 sys.path 再导入 core
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from core.project_instructions import (  # noqa: E402
    detect_category,
    extract_facts,
    instruction_file,
    instruction_origin,
)
from core.project_instructions.detect import _HEADER_CATEGORY_RE  # noqa: E402


def _sections(content: str) -> list[str]:
    return [line.rstrip() for line in content.splitlines() if line.startswith("## ")]


def main() -> int:
    # Windows 控制台默认 GBK：不显式设 UTF-8，中文 JSON 会写到一半报 UnicodeEncodeError
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass
    parser = argparse.ArgumentParser()
    parser.add_argument("cwd", nargs="?", default=".")
    parser.add_argument("--uuid", default="", help="工作区 uuid（读 workspaces.json 的 category）")
    args = parser.parse_args()

    cwd = str(Path(args.cwd).resolve())
    category, category_source = detect_category(cwd, args.uuid)
    filename = instruction_file(cwd)
    content = ""
    if filename:
        try:
            content = (Path(cwd) / filename).read_text(encoding="utf-8")
        except OSError:
            content = ""

    # profile 里声明的语言优先于磁盘推断（工作区常有 vendored 的 js 压过主语言）
    from core.workspace.workspaces import get_workspace_meta

    profile = (get_workspace_meta(args.uuid) or {}).get("profile") if args.uuid else {}
    facts = extract_facts(cwd, category, profile or {})

    result = {
        "cwd": cwd,
        "instruction_file": filename,
        "origin": instruction_origin(content if filename else None),
        "category": category,
        "category_source": category_source,
        "declared_category": _declared_raw(content),
        "sections": _sections(content),
        "has_maintenance_block": "AGENTS-GENERATED:START" in content,
        "pending_slots": _pending_slots(content),
        "line_count": len(content.splitlines()) if content else 0,
        "manifests": facts["manifests"],
        "facts": facts,
        "health": {
            "line_count": len(content.splitlines()) if content else 0,
            "line_budget": 50,
            "over_budget": bool(content) and len(content.splitlines()) > 50,
            "structure": {
                "has_commands": "## 命令" in content,
                "has_filemap": any(h in content for h in ("## 目录", "## 文件", "- 目录：")),
                "has_maintenance_note": "不要整篇重写" in content,
            },
        },
    }

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _declared_raw(content: str) -> str | None:
    """文件头里写的类别原名（"编程项目"），仅供调试；id 判定由 core 负责。"""
    for line in content.splitlines()[:20]:
        match = _HEADER_CATEGORY_RE.search(line)
        if match:
            return match.group(1)
    return None


def _pending_slots(content: str) -> list[str]:
    """「标签：（待补…）」里的标签名，供技能汇报剩余缺口。"""
    import re

    slots: list[str] = []
    for i, line in enumerate(content.splitlines()):
        if not re.search(r"（待补[^）]*）", line):
            continue
        # 整行只有「（待补）」时没有标签，用行号占位（与 fill_slots 口径一致）
        label = line.split("：", 1)[0].lstrip("- ").strip() if "：" in line else f"L{i + 1}"
        if label:
            slots.append(label)
    return slots


if __name__ == "__main__":
    raise SystemExit(main())
