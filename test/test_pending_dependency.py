"""依赖护栏：core/pending 是纯叶子，不 import 其它 core 模块。"""

from __future__ import annotations

import ast
from pathlib import Path

PENDING_DIR = Path(__file__).resolve().parents[1] / "core" / "pending"


def test_pending_package_has_no_core_imports():
    offenders: list[str] = []
    for path in sorted(PENDING_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    continue  # 包内相对 import 允许
                names = [node.module or ""]
            for name in names:
                if name == "core" or name.startswith("core."):
                    offenders.append(f"{path.name}:{node.lineno}: {name}")
    assert offenders == []


def test_pending_imports_only_stdlib_and_self():
    allowed = {
        "__future__", "dataclasses", "typing", "json", "logging", "os", "tempfile",
        "threading", "time", "pathlib",
    }
    offenders: list[str] = []
    for path in sorted(PENDING_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root not in allowed:
                        offenders.append(f"{path.name}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    continue
                root = (node.module or "").split(".")[0]
                if root not in allowed:
                    offenders.append(f"{path.name}: from {node.module}")
    assert offenders == []


def _module_imports(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom) and not node.level:
            out.append((node.lineno, node.module or ""))
    return out


def _assert_no_imports(paths: list[Path], banned: tuple[str, ...]) -> None:
    offenders: list[str] = []
    for path in paths:
        for lineno, name in _module_imports(path):
            if any(name == b or name.startswith(b + ".") for b in banned):
                offenders.append(f"{path.name}:{lineno}: {name}")
    assert offenders == []


def test_new_pending_runtime_modules_respect_layer_boundaries():
    root = Path(__file__).resolve().parents[1]
    approval = root / "core" / "approval"
    _assert_no_imports(
        [approval / "approval_runtime.py", approval / "permission_card.py",
         approval / "permission_decider.py"],
        ("web", "core.interfaces", "core.session", "core.session_runner_runtime"),
    )
    runtime = root / "core" / "session_runner_runtime"
    _assert_no_imports(
        [runtime / "tool_coordinator.py"],
        ("web", "core.interfaces"),
    )
    session = root / "core" / "session"
    _assert_no_imports(
        [session / "pending_lifecycle.py"],
        ("web", "core.interfaces", "core.approval", "core.session_runner_runtime"),
    )
    _assert_no_imports(
        [session / "pending_recovery.py"],
        ("web", "core.interfaces", "core.approval", "core.session_runner_runtime"),
    )
