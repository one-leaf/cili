"""独立导入冒烟：core 下每个模块都必须能单独 import（M3）。

导入环与「半初始化模块取属性」在整包按顺序加载时常常被掩盖——先被别处
导入的子模块会把依赖预先塞进 sys.modules。这里逐个以全新子进程导入，
才能暴露真实的首导入顺序问题。

代价是每个模块一个子进程，整批约 1 分钟；已并入 CI 全量。
"""

from __future__ import annotations

import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _core_modules() -> list[str]:
    """core 包内可导入模块（跳过技能自带的脚本目录：横线目录名不是合法包名）。"""
    modules: list[str] = []
    for path in (ROOT / "core").rglob("*.py"):
        rel = path.relative_to(ROOT).with_suffix("")
        parts = rel.parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if "__pycache__" in parts or "scripts" in parts:
            continue
        if any(not part.isidentifier() for part in parts):
            continue
        modules.append(".".join(parts))
    return sorted(set(modules))


@pytest.mark.parametrize("module", _core_modules())
def test_module_imports_standalone(module: str):
    """在干净解释器里 `import <module>` 成功。"""
    result = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    )
    if result.returncode != 0:
        pytest.fail(f"{module} 独立导入失败：\n{result.stderr[-2000:]}")
