"""架构边界守护：core 不反向依赖接入端（web / bootstrap / core.interfaces）。

规则（见 CLAUDE.md「模块解耦」）：
- ``core/`` 不 import ``web`` 与 ``bootstrap``；
- ``core/``（除 ``core/interfaces/`` 自身与组合根 ``core/app_context.py``）不 import ``core.interfaces``。

只看运行期 import：跳过 ``if TYPE_CHECKING:`` 分支（仅类型标注）。
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "core"

_ALLOW_INTERFACES = {CORE / "app_context.py"}


class _StripTypeChecking(ast.NodeTransformer):
    def visit_If(self, node: ast.If):
        if isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            return None
        return self.generic_visit(node)


def _runtime_import_lines(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    tree = _StripTypeChecking().visit(tree)
    ast.fix_missing_locations(tree)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            found.append((node.lineno, node.module))
    return found


def _iter_core_files():
    for path in sorted(CORE.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        yield path


def _violations(prefixes: tuple[str, ...], *, skip=()) -> list[str]:
    bad: list[str] = []
    for path in _iter_core_files():
        if path in skip:
            continue
        for lineno, name in _runtime_import_lines(path):
            if any(name == p or name.startswith(p + ".") for p in prefixes):
                rel = path.relative_to(ROOT).as_posix()
                bad.append(f"{rel}:{lineno} -> {name}")
    return bad


def test_core_does_not_import_web_or_bootstrap():
    bad = _violations(("web", "bootstrap"))
    assert not bad, "core 不得反向依赖接入端/启动层:\n" + "\n".join(bad)


def test_core_only_composition_root_imports_interfaces():
    skip = _ALLOW_INTERFACES | {
        p for p in _iter_core_files() if (CORE / "interfaces") in p.parents
    }
    bad = _violations(("core.interfaces",), skip=skip)
    assert not bad, "core 仅组合根 app_context 可 import core.interfaces:\n" + "\n".join(bad)


def test_llm_package_exports_are_lazy():
    """只取 core.llm 的类型不应拉起 adapter / client / httpx。"""
    import subprocess
    import sys

    code = (
        "import sys; import core.llm; "
        "from core.llm import Message; "
        "bad = [m for m in ('core.llm.anthropic', 'core.llm.openai', "
        "'core.llm.client', 'httpx') if m in sys.modules]; "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
