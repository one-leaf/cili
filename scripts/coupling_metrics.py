"""耦合指标统计（需求基线 §一 的 C1–C5）。

用法（任意目录，默认统计脚本所在的 cili 项目；项目位置可用 --root 指定）：

    python coupling_metrics.py                 # 打印全部指标
    python coupling_metrics.py --check         # 只断言目标值，不达标时退出码 1
    python coupling_metrics.py --root E:/AI/cili

设计目的：把「降低耦合」从主观判断变成可复跑的数字。改动前后各跑一次对比即可。
纯标准库（ast），不导入被测代码，因此不会触发任何运行时依赖。
"""

from __future__ import annotations

import argparse
import ast
import collections
import pathlib
import re
import sys

# 项目根：显式 --root 优先，否则从脚本位置向上找含 main.py 与 core/ 的目录。
# 脚本放在工作区 scripts/ 下，不再与程序仓库同层，不能再用「上一级目录」推导；
# 工作区根目录（含 .cili/ 的那个）不算项目根，继续向上找。
ROOT: pathlib.Path
CORE: pathlib.Path


def find_project_root(start: pathlib.Path) -> pathlib.Path | None:
    """从 start 向上找 cili 程序仓库根（含 main.py 与 core/tools/registry.py）。"""
    for parent in (start, *start.parents):
        if (parent / "main.py").is_file() and (parent / "core" / "tools" / "registry.py").is_file():
            return parent
    return None

# 需求基线 §四 的目标值（未达标的项在 --check 时报告；None = 只统计不设目标）
TARGETS = {
    "runner_private": 0,          # R1：全仓 core/ 的 runner._* 归零
    "provider_private": 0,        # R1：providers 里归零（防「挪进 providers 刷指标」）
    "test_private_patches": 10,   # R1：测试对私有方法的 patch ≤ 10
    "private_getattr": 30,        # R1：跨对象 getattr(obj, "_x") 私有访问（B1/B3 后基线）
    "gate_calls": 0,              # R2：工具内门禁调用归零
    "base_gate_methods": 0,       # R2：Tool 基类的门禁转发方法归零
    "config_tool_users": 0,       # R2：依赖 core.config 的工具归零
    "scc_groups": 0,              # R3：循环依赖组数（B5/B6 后归零，后续不得回涨）
    "cycle_breaking_edges": 0,    # R3：破环必需的延迟导入边（环已消除）
    "consumed_waterfalls": 4,     # R4：被消费的 waterfall 点 ≥ 4
    "lifecycle_emit_points": 4,   # R5：生命周期 emit 钩子点 ≥ 4
    "paths_imports_config": 0,    # R7：paths 不得 import config（0 = 不得依赖）
    "config_fan_in": 40,          # R7：config 被依赖次数 ≤ 40（主指标）
    "config_path_consumers": 0,   # R7：import core.config 常量类路径符号的文件数 → 0
    "config_lines": None,         # R7：config.py 行数只记录、不设目标（不限制）
    # 只统计、不设目标
    "deferred_imports": None,     # 全部延迟导入（参考值，不设目标）
    "infra_tool_files": None,
}

GATE_PATTERN = re.compile(
    r"(_write_intent|_read_intent|command_verdict|url_verdict|_approval_exempt|"
    r"_decision_result|_pending_permission|_path_gate|_write_gate|_read_gate|"
    r"_relative_escape_guard|_teen_[a-z_]*guard|_workflow_definition_guard)"
)
INFRA_PREFIXES = {
    "core.config", "core.security", "core.llm", "core.session.session", "core.browser.browser_service",
    "core.agent_mailbox", "core.tool_limits", "core.memory.memory_service", "core.textbooks",
    "core.workflows", "core.cron",
}


def module_name(path: pathlib.Path) -> str | None:
    if path.name == "__init__.py":
        return None
    return "core." + ".".join(path.relative_to(CORE).with_suffix("").parts)


def iter_modules() -> dict[pathlib.Path, str]:
    out = {}
    for path in CORE.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        name = module_name(path)
        if name:
            out[path] = name
    return out


def module_edges(
    modules: dict[pathlib.Path, str], *, include_type_checking: bool = False
) -> tuple[set[tuple[str, str]], collections.Counter]:
    """返回 (去重依赖边, 函数内延迟导入语句计数)。

    延迟导入按语句计：同一 import 行出现在 if/for/函数体内即算一条。

    ``if TYPE_CHECKING:`` 块内的导入只在类型检查期存在，运行期不产生依赖，
    因此不计入边与延迟导入——否则会多出一个删不掉的虚环（如 todo_store → session）。
    """
    names = set(modules.values())
    edges: set[tuple[str, str]] = set()
    deferred: collections.Counter = collections.Counter()
    for path, name in modules.items():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        top_level = {id(node) for node in tree.body}
        skipped = set() if include_type_checking else _type_checking_nodes(tree)

        def resolve(target: str) -> str | None:
            candidate = target
            while candidate.count(".") >= 1:
                if candidate in names:
                    return candidate
                candidate = ".".join(candidate.split(".")[:-1])
            return None

        for node in ast.walk(tree):
            if id(node) in skipped:
                continue
            targets: list[str] = []
            if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                targets = [node.module]
            elif isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            for target in targets:
                if not target.startswith("core."):
                    continue
                resolved = resolve(target)
                if resolved is None or resolved == name:
                    continue
                edges.add((name, resolved))
                if id(node) not in top_level:
                    deferred[(name, resolved)] += 1
    return edges, deferred


def _type_checking_nodes(tree: ast.AST) -> set[int]:
    """``if TYPE_CHECKING:`` 分支下的全部节点 id（这些导入运行期不执行）。"""
    skipped: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.dump(node.test):
            for child in ast.walk(node):
                skipped.add(id(child))
    return skipped


def strongly_connected(edges: set[tuple[str, str]]) -> list[list[str]]:
    graph: dict[str, set[str]] = collections.defaultdict(set)
    for src, dst in edges:
        graph[src].add(dst)
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    result: list[list[str]] = []
    counter = [0]

    def visit(node: str) -> None:
        index[node] = low[node] = counter[0]
        counter[0] += 1
        stack.append(node)
        on_stack.add(node)
        for nxt in graph.get(node, ()):
            if nxt not in index:
                visit(nxt)
                low[node] = min(low[node], low[nxt])
            elif nxt in on_stack:
                low[node] = min(low[node], index[nxt])
        if low[node] == index[node]:
            group = []
            while True:
                item = stack.pop()
                on_stack.discard(item)
                group.append(item)
                if item == node:
                    break
            if len(group) > 1:
                result.append(sorted(group))

    for node in list(graph):
        if node not in index:
            visit(node)
    return result


def cycle_breaking(deferred: collections.Counter, groups: list[list[str]]) -> tuple[int, int]:
    """延迟导入中真正处于某个环内（两端同属一个 SCC）的部分。

    这类导入提到顶层必然成环，是「依赖本身环状」的证据；
    其余延迟导入只是懒加载，与循环依赖无关。
    """
    edges = 0
    statements = 0
    for (src, dst), count in deferred.items():
        for group in groups:
            if src in group and dst in group:
                edges += 1
                statements += count
                break
    return edges, statements


def count_lines(pattern: re.Pattern, path: pathlib.Path) -> int:
    total = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or re.match(r"\s*def ", line):
            continue
        total += len(pattern.findall(stripped))
    return total


def runner_private() -> dict[str, int]:
    """全仓 core/ 的 runner._* 访问，按目录分桶。"""
    buckets: collections.Counter = collections.Counter()
    pattern = re.compile(r"\brunner\._")
    for path in CORE.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().startswith("#"):
                continue
            hits = len(pattern.findall(line))
            if not hits:
                continue
            rel = path.relative_to(CORE).as_posix()
            if rel.startswith("runtime/providers/"):
                buckets["providers"] += hits
            elif rel.startswith("session_runner_runtime/"):
                buckets["runtime"] += hits
            elif rel.startswith("tools/"):
                buckets["tools"] += hits
            else:
                buckets["other"] += hits
    return dict(buckets)


def private_getattr() -> dict[str, int]:
    """全仓 ``getattr(<obj>, "_x")`` 形式的跨对象私有访问，按顶层目录分桶。

    ``runner_private`` 只数 ``runner._*`` 字面量；契约化过程中大量访问改成了
    ``getattr(runner, "_x", ...)``，字面量指标因此「形式达标」。这项把它们
    计入，避免再用 getattr 把私有依赖藏回来。

    不计入：
    - ``core/kernel/``：``TurnContext`` 的职责就是把宿主私有状态包成契约，
      它对 ``self._host`` 的 getattr 是契约实现本身，不是绕过。
    - ``getattr(self, "_x")`` / ``getattr(cls, ...)``：本类读自己的可选属性。
    """
    buckets: collections.Counter = collections.Counter()
    for path in CORE.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(CORE).as_posix()
        if rel.startswith("kernel/"):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (isinstance(func, ast.Name) and func.id == "getattr"):
                continue
            if len(node.args) < 2:
                continue
            target, name = node.args[0], node.args[1]
            if not (isinstance(name, ast.Constant) and isinstance(name.value, str)
                    and name.value.startswith("_") and len(name.value) > 1):
                continue
            if isinstance(target, ast.Name) and target.id in ("self", "cls"):
                continue
            buckets[rel.split("/")[0] if "/" in rel else rel] += 1
    return dict(buckets)


def tool_metrics() -> tuple[dict[str, int], int, int]:
    gate_per_file = {}
    infra_files = 0
    tools = [p for p in (CORE / "tools").glob("*.py")
             if p.name not in ("__init__.py", "base.py", "registry.py")]
    for path in tools:
        count = count_lines(GATE_PATTERN, path)
        if count:
            gate_per_file[path.name] = count
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        deps = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                deps.add(".".join(node.module.split(".")[:2]))
            elif isinstance(node, ast.Import):
                deps.update(".".join(a.name.split(".")[:2]) for a in node.names)
        if deps & INFRA_PREFIXES:
            infra_files += 1
    return gate_per_file, infra_files, len(tools)


def config_tool_users() -> int:
    """import core.config 的工具实现文件数（R7 之后应改为依赖 core.paths）。"""
    total = 0
    for path in (CORE / "tools").glob("*.py"):
        if path.name in ("__init__.py", "base.py", "registry.py"):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if re.search(r"^\s*(from core\.config import|import core\.config)", text, re.M):
            total += 1
    return total


# 两类符号的边界不同：常量/纯路径计算要全部迁到 core.paths（→0）；
# 查索引的 get_workspace_* 必须留在 config（迁走会让 paths → workspaces → paths 成环）。
CONFIG_CONSTANT_SYMBOLS = {
    "PROJECT_ROOT", "DATA_ROOT", "DATA_DIR", "SYSTEM_DATA_DIR",
    "SYSTEM_WORKSPACE_UUID", "GLOBAL_CONFIG_PATH", "WORKSPACES_JSON",
    "sessions_dir_for_data_dir",
}
CONFIG_QUERY_SYMBOLS = {
    "get_workspace_data_dir", "get_workspace_tools_dir",
    "get_workspace_sessions_dir", "get_workspace_cwd", "workspaces_root",
}


def config_symbol_consumers() -> tuple[int, int]:
    """import core.config 里路径符号的文件数：(常量类, 查索引类)。

    常量类应归零（R7 迁移进度）；查索引类设计上保留，只记录。
    """
    constants = queries = 0
    for path in CORE.rglob("*.py"):
        if "__pycache__" in path.parts or path.name == "config.py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        got_const = got_query = False
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "core.config":
                for alias in node.names:
                    if alias.name in CONFIG_CONSTANT_SYMBOLS:
                        got_const = True
                    elif alias.name in CONFIG_QUERY_SYMBOLS:
                        got_query = True
        constants += got_const
        queries += got_query
    return constants, queries


def workspace_query_functions_in_config() -> int:
    """config.py 里仍要读工作区索引的函数数（应保持不迁，用于确认边界）。"""
    tree = ast.parse((CORE / "config.py").read_text(encoding="utf-8"))
    names = ("get_workspace_data_dir", "get_workspace_tools_dir",
             "get_workspace_sessions_dir", "get_workspace_cwd", "workspaces_root")
    return sum(1 for node in tree.body
               if isinstance(node, ast.FunctionDef) and node.name in names)


def base_gate_methods() -> int:
    path = CORE / "tools" / "base.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    total = 0
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "Tool":
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if GATE_PATTERN.fullmatch(item.name):
                        total += 1
    return total


def lifecycle_emit_points() -> int:
    """生命周期 emit 钩子点数：声明的四个点里，core/ 中确有分发调用的数量。"""
    names = ("session/start", "session/end", "subagent/start", "subagent/end")
    source = "\n".join(
        p.read_text(encoding="utf-8", errors="replace")
        for p in CORE.rglob("*.py") if "__pycache__" not in p.parts
    )
    return sum(1 for name in names if f'"{name}"' in source)


def consumed_waterfalls() -> int:
    total = 0
    for path in CORE.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if re.search(r"=\s*hooks_bridge\.waterfall", line):
                total += 1
    return total


def test_private_patches() -> int:
    total = 0
    for path in (ROOT / "test").rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="replace")
        total += len(re.findall(r"patch\.object\(\s*runner\s*,\s*[\"']_", text))
    return total


def paths_imports_config() -> bool:
    text = (CORE / "paths.py").read_text(encoding="utf-8", errors="replace")
    return bool(re.search(r"^\s*(from core\.config import|import core\.config)", text, re.M)
                or re.search(r"from \.config import", text))


def main() -> int:
    global ROOT, CORE
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="断言目标值，不达标退出码 1")
    parser.add_argument("--root", default=None,
                        help="cili 程序仓库根目录（默认从脚本位置向上自动查找）")
    args = parser.parse_args()

    root = pathlib.Path(args.root) if args.root else find_project_root(
        pathlib.Path(__file__).resolve().parent)
    if root is None or not (root / "core").is_dir():
        parser.error("找不到 cili 程序仓库根（含 main.py 与 core/）；请用 --root 指定")
    ROOT = root.resolve()
    CORE = ROOT / "core"
    print(f"项目根: {ROOT}\n")

    modules = iter_modules()
    edges, deferred = module_edges(modules)
    edges_all, _ = module_edges(modules, include_type_checking=True)
    groups = strongly_connected(edges)
    cyc_edges, cyc_statements = cycle_breaking(deferred, groups)
    private = runner_private()
    getattr_private = private_getattr()
    gate_per_file, infra_files, tool_count = tool_metrics()

    fan_in = collections.Counter()
    for src, dst in edges:
        fan_in[dst] += 1

    const_consumers, query_consumers = config_symbol_consumers()
    metrics = {
        "modules": len(modules),
        "edges": len(edges),
        "edges_with_type_checking": len(edges_all),
        "modules_with_edges": len({src for src, _ in edges}),
        "scc_groups": len(groups),
        "scc_largest": max((len(g) for g in groups), default=0),
        "deferred_imports": sum(deferred.values()),
        "cycle_breaking_edges": cyc_edges,
        "cycle_breaking_statements": cyc_statements,
        "runner_private": sum(private.values()),
        "provider_private": private.get("providers", 0),
        "test_private_patches": test_private_patches(),
        "private_getattr": sum(getattr_private.values()),
        "gate_calls": sum(gate_per_file.values()),
        "gate_files": len(gate_per_file),
        "infra_tool_files": infra_files,
        "tool_files": tool_count,
        "config_tool_users": config_tool_users(),
        "base_gate_methods": base_gate_methods(),
        "consumed_waterfalls": consumed_waterfalls(),
        "lifecycle_emit_points": lifecycle_emit_points(),
        "paths_imports_config": int(paths_imports_config()),
        "config_path_consumers": const_consumers,
        "config_query_consumers": query_consumers,
        "workspace_query_functions_in_config": workspace_query_functions_in_config(),
        "config_fan_in": fan_in["core.config"],
        "config_lines": len((CORE / "config.py").read_text(encoding="utf-8").splitlines()),
    }

    print("=== 耦合指标（C1–C5）===")
    print(f"C1 模块数            {metrics['modules']}")
    print(f"C1 去重依赖边        {metrics['edges']}（运行期，含 TYPE_CHECKING 为 "
          f"{metrics['edges_with_type_checking']}；有出边的模块 {metrics['modules_with_edges']}）")
    print(f"C2 循环依赖组        {metrics['scc_groups']} 组，最大 {metrics['scc_largest']} 个")
    print(f"C2 函数内 core 导入  {metrics['deferred_imports']} 处"
          f"（其中环内 {metrics['cycle_breaking_statements']} 处 / "
          f"{metrics['cycle_breaking_edges']} 条边）")
    print(f"C3 Tool 基类门禁方法 {metrics['base_gate_methods']}")
    print(f"C4 工具内门禁调用    {metrics['gate_calls']}（分布在 {metrics['gate_files']}/{metrics['tool_files']} 个文件）")
    print(f"C4 依赖基础设施的工具 {metrics['infra_tool_files']}/{metrics['tool_files']}"
          f"（其中 import core.config 的 {metrics['config_tool_users']} 个）")
    print(f"C5 runner._* 全仓   {metrics['runner_private']}"
          f"（providers {metrics['provider_private']}）")
    print(f"R1 测试私有 patch    {metrics['test_private_patches']}")
    detail = " ".join(f"{k}={v}" for k, v in sorted(getattr_private.items(), key=lambda kv: -kv[1])[:5])
    print(f"R1 getattr 私有访问  {metrics['private_getattr']}（{detail}）")
    print(f"R4 被消费的 waterfall {metrics['consumed_waterfalls']}")
    print(f"R5 生命周期 emit 点   {metrics['lifecycle_emit_points']}")
    print(f"R7 config fan-in     {metrics['config_fan_in']}"
          f" / paths 依赖 config {'是' if metrics['paths_imports_config'] else '否'}"
          f" / 行数 {metrics['config_lines']}（不设目标）")
    print(f"R7 路径符号消费者    {metrics['config_path_consumers']} 个文件（常量类 → 0）"
          f"；查索引类 {metrics['config_query_consumers']} 个（设计上保留，"
          f"config 内 {metrics['workspace_query_functions_in_config']} 个函数）")

    print("\n=== 循环依赖组 ===")
    for group in sorted(groups, key=len, reverse=True):
        print(f"  [{len(group)}] " + ", ".join(g.replace("core.", "") for g in group))

    if not args.check:
        print("\n=== 门禁调用最多的文件 ===")
        for name, count in sorted(gate_per_file.items(), key=lambda kv: -kv[1])[:10]:
            print(f"  {name:24s} {count}")
        return 0

    print("\n=== 目标检查 ===")
    failed = []
    checks = [
        ("R1 runner_private", metrics["runner_private"], TARGETS["runner_private"], "le"),
        ("R1 provider_private", metrics["provider_private"], TARGETS["provider_private"], "le"),
        ("R1 test_private_patches", metrics["test_private_patches"], TARGETS["test_private_patches"], "le"),
        ("R1 private_getattr", metrics["private_getattr"], TARGETS["private_getattr"], "le"),
        ("R2 gate_calls", metrics["gate_calls"], TARGETS["gate_calls"], "le"),
        ("R2 base_gate_methods", metrics["base_gate_methods"], TARGETS["base_gate_methods"], "le"),
        ("R2 config_tool_users", metrics["config_tool_users"], TARGETS["config_tool_users"], "le"),
        ("R3 scc_groups", metrics["scc_groups"], TARGETS["scc_groups"], "le"),
        ("R3 cycle_breaking_edges", metrics["cycle_breaking_edges"], TARGETS["cycle_breaking_edges"], "le"),
        ("R4 consumed_waterfalls", metrics["consumed_waterfalls"], TARGETS["consumed_waterfalls"], "ge"),
        ("R5 lifecycle_emit_points", metrics["lifecycle_emit_points"], TARGETS["lifecycle_emit_points"], "ge"),
        ("R7 paths_imports_config", metrics["paths_imports_config"], TARGETS["paths_imports_config"], "le"),
        ("R7 config_fan_in", metrics["config_fan_in"], TARGETS["config_fan_in"], "le"),
        ("R7 config_path_consumers", metrics["config_path_consumers"], TARGETS["config_path_consumers"], "le"),
        ("R7 config_lines", metrics["config_lines"], TARGETS["config_lines"], "le"),
    ]
    for label, value, target, direction in checks:
        if target is None:
            print(f"  --   {label:26s} {value:>5} (只记录，不设目标)")
            continue
        ok = value <= target if direction == "le" else value >= target
        print(f"  {'OK  ' if ok else 'FAIL'} {label:26s} {value:>5} (目标 {'≤' if direction == 'le' else '≥'} {target})")
        if not ok:
            failed.append(label)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
