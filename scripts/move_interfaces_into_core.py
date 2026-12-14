"""把 interfaces/ 移入 core/interfaces/ 并改限定名。

    python scripts/move_interfaces_into_core.py --dry-run
    python scripts/move_interfaces_into_core.py --apply

只做机械改动：
1. ``git mv interfaces core/interfaces``
2. 全仓 ``interfaces.<x>`` → ``core.interfaces.<x>``（不含已有的 ``core.interfaces.``）
3. ``from interfaces import ...`` → ``from core.interfaces import ...``
4. ``import interfaces`` → ``import core.interfaces``

用户脚本目录（``workspaces/``）与 ``data/`` 不在范围内。
改完必须手工跑 ``ruff`` 与全量测试。
"""

from __future__ import annotations

import argparse
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent

SCAN_DIRS = ("core", "web", "bootstrap", "scripts", "test", "main.py")


def iter_files():
    for entry in SCAN_DIRS:
        path = ROOT / entry
        if path.is_file():
            yield path
        elif path.is_dir():
            for p in path.rglob("*.py"):
                if "__pycache__" not in p.parts:
                    yield p


def rewrite(dry: bool) -> tuple[int, int]:
    changes = 0
    files = 0
    for path in iter_files():
        text = path.read_text(encoding="utf-8")
        original = text
        # 包路径：interfaces.qq.inbound → core.interfaces.qq.inbound
        # 负向断言防止二次运行把 core.interfaces. 改成 core.core.interfaces.
        text = re.sub(r"(?<!core\.)\binterfaces\.", "core.interfaces.", text)
        # 包名导入形态
        text = re.sub(r"\bfrom interfaces import", "from core.interfaces import", text)
        text = re.sub(r"\bimport interfaces\b", "import core.interfaces", text)
        if text != original:
            n = original.count("interfaces")
            files += 1
            changes += n
            if dry:
                print(f"  {path.relative_to(ROOT)}: {n} 处")
            else:
                path.write_text(text, encoding="utf-8")
    return changes, files


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if args.apply == args.dry_run:
        print("必须且只能指定 --dry-run 或 --apply 之一", file=sys.stderr)
        return 2

    src = ROOT / "interfaces"
    dst = ROOT / "core" / "interfaces"
    if not src.is_dir():
        print(f"源目录不存在: {src}", file=sys.stderr)
        return 1
    if dst.exists():
        print(f"目标已存在: {dst}", file=sys.stderr)
        return 1

    print("[interfaces] 移动到 core/interfaces/")
    if args.apply:
        subprocess.run(["git", "mv", "interfaces", "core/interfaces"], cwd=ROOT, check=True)

    count, files = rewrite(args.dry_run)
    print(f"[interfaces] {'将' if args.dry_run else '已'}改 {count} 处引用（{files} 个文件）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
