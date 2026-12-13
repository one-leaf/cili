"""D1 建包助手：把一个包内的模块从 core/ 根目录移到 core/<pkg>/，并改限定名。

    python scripts/d1_move_package.py platform --dry-run
    python scripts/d1_move_package.py platform --apply

只做机械改动：
1. ``git mv core/<m>.py core/<pkg>/<m>.py``
2. 全仓 ``core.<m>`` → ``core.<pkg>.<m>``（按词边界，``core.session.session`` 不会命中
   ``core.session.session_format``）
3. 包内模块互相引用写成相对形式 ``from .<m> import ...``（避免包内顶层名循环重演）
4. ``from core import a, b`` 拆成两条 import（搬走的与留下的分开）

用户脚本目录（``workspaces/``）与 ``data/`` 不在范围内。改完必须手工跑
``ruff check`` 与全量测试。
"""

from __future__ import annotations

import argparse
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent

# 包 → 模块清单（与 docs/design/d1-packaging-plan-2026-12-13.md 一致）
PACKAGES = {
    "platform": [
        "updater", "upgrade_archive", "restart", "port_guard", "win_locks",
        "process_utils", "pip_mirror", "temp_dirs", "node_identity", "account_ids",
    ],
    "prompt": ["prompt_builder", "prompt_sections", "dynamic_context", "context_report"],
    "browser": [
        "browser_paths", "browser_service", "browser_session", "browser_chrome",
        "browser_worker", "browser_tabs", "browser_snapshot", "browser_url_policy",
    ],
    "memory": [
        "memory_store", "memory_journal", "memory_pipeline", "memory_service",
        "memory_maintenance", "memory_paths",
    ],
    "turn": ["turn_dispatch", "turn_hooks", "turn_queue", "handoff", "exec_state"],
    "session": [
        "session", "session_control", "session_events", "session_format",
        "session_modes", "session_owner", "session_purge", "session_registry",
        "session_runner", "session_timeline", "session_title", "base_session_runner",
    ],
    "workspace": [
        "workspaces", "workspace_git", "workspace_layout", "workspace_migration",
        "workspace_migration_state", "workspace_relocation", "workspace_wizard",
        "layout_migration",
    ],
}

SCAN_DIRS = ("core", "web", "interfaces", "bootstrap", "scripts", "test", "main.py")

_FROM_CORE = re.compile(r"^(\s*)from core import (.+)$")


def iter_files():
    for entry in SCAN_DIRS:
        path = ROOT / entry
        if path.is_file():
            yield path
        elif path.is_dir():
            for p in path.rglob("*.py"):
                if "__pycache__" not in p.parts:
                    yield p


def _split_core_imports(text: str, pkg: str, moved: set[str]) -> str:
    """拆 ``from core import a, b``：搬走的挪到 ``from core.<pkg> import``。"""
    out = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        m = _FROM_CORE.match(body)
        if not m or "(" in body:
            out.append(line)
            continue
        indent, names = m.group(1), m.group(2)
        parts = [n.strip() for n in names.split(",") if n.strip()]
        keep = [n for n in parts if n.split(" as ")[0].strip() not in moved]
        move = [n for n in parts if n.split(" as ")[0].strip() in moved]
        if not move:
            out.append(line)
            continue
        nl = "\r\n" if line.endswith("\r\n") else "\n"
        if keep:
            out.append(f"{indent}from core import {', '.join(keep)}{nl}")
        out.append(f"{indent}from core.{pkg} import {', '.join(move)}{nl}")
    return "".join(out)


def _relativize_intra_package(text: str, pkg: str, modules: list[str]) -> str:
    """包内模块互相引用改相对形式：``from core.pkg.x import`` → ``from .x import``。"""
    for m in modules:
        text = re.sub(rf"\bfrom core\.{pkg}\.{m}\b", f"from .{m}", text)
        text = re.sub(rf"\bimport core\.{pkg}\.{m}\b", f"from . import {m}", text)
    return text


def rewrite(dry: bool, pkg: str, modules: list[str]) -> int:
    """改限定名：``core.m`` 与 ``from core import m`` 两种形态都处理。"""
    patterns = [(re.compile(rf"\bcore\.{m}\b"), f"core.{pkg}.{m}") for m in modules]
    changed_files = 0
    changes = 0
    for path in iter_files():
        text = path.read_text(encoding="utf-8")
        original = text
        for pat, repl in patterns:
            text = pat.sub(repl, text)
        text = _split_core_imports(text, pkg, set(modules))
        # 包内文件改成相对导入
        if path.parent == ROOT / "core" / pkg:
            text = _relativize_intra_package(text, pkg, modules)
        if text != original:
            n = sum(len(pat.findall(original)) for pat, _ in patterns)
            changed_files += 1
            changes += n
            if dry:
                print(f"  {path.relative_to(ROOT)}: {n} 处")
            else:
                path.write_text(text, encoding="utf-8")
    return changes, changed_files


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("package", choices=sorted(PACKAGES))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if args.apply == args.dry_run:
        print("必须且只能指定 --dry-run 或 --apply 之一", file=sys.stderr)
        return 2

    pkg = args.package
    modules = PACKAGES[pkg]
    dest = ROOT / "core" / pkg
    missing = [m for m in modules if not (ROOT / "core" / f"{m}.py").exists()]
    if missing:
        print(f"源文件不存在: {missing}", file=sys.stderr)
        return 1

    print(f"[{pkg}] 移动 {len(modules)} 个模块 → core/{pkg}/")
    if args.apply:
        dest.mkdir(exist_ok=True)
        for m in modules:
            subprocess.run(
                ["git", "mv", f"core/{m}.py", f"core/{pkg}/{m}.py"], cwd=ROOT, check=True
            )
        init = dest / "__init__.py"
        if not init.exists():
            init.write_text(
                f'"""{pkg} 子包（D1 建包：从 core/ 根目录迁入）。"""\n', encoding="utf-8"
            )

    count, files = rewrite(args.dry_run, pkg, modules)
    print(f"[{pkg}] {'将' if args.dry_run else '已'}改 {count} 处引用（{files} 个文件）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
