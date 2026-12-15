"""python 代码写/删目标收集：AST 静态分析路径权限门。

Pass1 收集别名（os/shutil/pathlib、from pathlib import Path as P）；
Pass2 简单符号表（字面量赋值 → 可解析路径，非字面量 → 动态）；
Pass3 扫函数调用，把写/删操作的目标收成 PathTarget 列表：

- os.remove/unlink/rmdir/removedirs → delete
- os.rename/renames/replace → delete(src) + write(dst)
- os.mkdir/makedirs → write
- shutil.rmtree → delete；shutil.move → delete+write；shutil.copy/copy2/copyfile/copytree → write(末参)
- Path(...).unlink/rmdir → delete；.rename/replace → delete+write；.mkdir/.touch/.write_text/.write_bytes → write
- Path(...).open / open(path, mode)：mode 含 w/a/x/+ → write，缺省或 r → 跳过（读），mode 动态 → 保守 write

非字面量参数（变量/调用/动态构造）→ dynamic=True（resolved=None），保守按越界待审。
已知局限：库方法内部（df.to_csv 等）AST 不可见，本轮只覆盖直接调用。
"""

from __future__ import annotations

import ast
import hashlib
import os

from core.security.path_target import OP_DELETE, OP_WRITE, PathTarget

_DYN = object()   # 动态/不可静态解析
_READ = object()  # 缺省读模式

_OS_DELETE_ATTRS = {"remove", "unlink", "rmdir", "removedirs"}
_OS_MKDIR_ATTRS = {"mkdir", "makedirs"}
_OS_RENAME_ATTRS = {"rename", "renames", "replace"}  # delete+write
_SHUTIL_DELETE_ATTRS = {"rmtree"}
_SHUTIL_MOVE_ATTRS = {"move"}
_SHUTIL_WRITE_ATTRS = {"copy", "copy2", "copyfile", "copytree"}
_PATH_DELETE_ATTRS = {"unlink", "rmdir"}
_PATH_RENAME_ATTRS = {"rename", "replace"}
_PATH_WRITE_ATTRS = {"mkdir", "touch", "write_text", "write_bytes"}
_OPEN_WRITE_CHARS = "wax+"


def _collect_aliases(tree):
    """收集 os/shutil/pathlib 模块别名与 Path 直接导入名。"""
    os_names = {"os"}
    shutil_names = {"shutil"}
    path_names = {"Path"}
    pathlib_mods = {"pathlib"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os":
                    os_names.add(alias.asname or "os")
                elif alias.name == "shutil":
                    shutil_names.add(alias.asname or "shutil")
                elif alias.name == "pathlib":
                    pathlib_mods.add(alias.asname or "pathlib")
        elif isinstance(node, ast.ImportFrom):
            if node.module == "pathlib":
                for alias in node.names:
                    if alias.name == "Path":
                        path_names.add(alias.asname or "Path")
            elif node.module == "os":
                for alias in node.names:
                    if alias.name == "path":
                        os_names.add(alias.asname or "path")
    return os_names, shutil_names, path_names, pathlib_mods


def _resolve_py_path(value: str, cwd: str) -> str:
    p = os.path.expanduser(value)
    if not os.path.isabs(p):
        p = os.path.join(cwd, p)
    return os.path.realpath(p)


class _Collector:
    def __init__(self, code: str, cwd: str, os_names, shutil_names, path_names, pathlib_mods):
        self.code = code
        self.cwd = cwd
        self.os_names = os_names
        self.shutil_names = shutil_names
        self.path_names = path_names
        self.pathlib_mods = pathlib_mods
        self.targets: list[PathTarget] = []
        # 节点 → 所属作用域；查找变量值时从当前作用域沿 parent 上溯
        self.owner: dict[int, _Scope] = {}
        self.module: _Scope = _Scope(None)
        self.current_scope: _Scope | None = None
        self.target_index = 0
        self.code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()[:16]
        # 当前扫描位置：取该行及之前最近一次赋值，避免"后赋值覆盖前赋值"
        self.current_line = 0

    # ── 表达式解析 ──────────────────────────────────────────────

    def resolve(self, node: ast.AST):
        """表达式 → 字面量路径 str | _DYN。"""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return str(node.value)
        if isinstance(node, ast.Name):
            return self.name_value(node.id)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            left = self.resolve(node.left)
            right = self.resolve(node.right)
            if left is _DYN or right is _DYN:
                return _DYN
            return os.path.join(left, right)
        if isinstance(node, ast.Call):
            joined = self._join_args(node)
            if joined is not None:
                return joined
        return _DYN

    def _lookup(self, name: str):
        """沿作用域链找名字的绑定：返回 (found_scope, entries) 或 (None, None)。

        参数视作动态绑定（调用方未知）。名字在某个作用域里被赋值过，就按该
        作用域的绑定额定（Python 语义），不再向上找同名常量。
        """
        scope = self.current_scope or self.module
        while scope is not None:
            if name in scope.params:
                return scope, None
            entries = scope.assignments.get(name)
            if entries:
                return scope, entries
            scope = scope.parent
        return None, None

    def _binding(self, name: str):
        """名字在当前行之前最近一次绑定 → (resolved, prefix, is_path)。"""
        found, entries = self._lookup(name)
        if found is None or entries is None:
            return _DYN, None, False
        resolved, prefix, is_path = _DYN, None, False
        for line, value, pref, path_like in entries:
            if line > self.current_line:
                break
            resolved, prefix, is_path = value, pref, path_like
        return resolved, prefix, is_path

    def name_value(self, name: str):
        """从符号表取"当前行之前最近一次赋值"的值；未绑定 → _DYN。"""
        return self._binding(name)[0]

    def name_prefix(self, name: str) -> str | None:
        return self._binding(name)[1]

    def _join_args(self, node: ast.Call):
        """Path(a, b) / pl.Path(a) / os.path.join(a, b) 的多参拼接。"""
        func = node.func
        parts = None
        if isinstance(func, ast.Attribute) and func.attr == "join":
            v = func.value
            if isinstance(v, ast.Attribute) and v.attr == "path" \
                    and isinstance(v.value, ast.Name) and v.value.id in self.os_names:
                parts = node.args
            elif isinstance(v, ast.Name) and v.id in self.os_names:
                parts = node.args
        elif isinstance(func, ast.Name) and func.id in self.path_names:
            parts = node.args
        elif isinstance(func, ast.Attribute) and func.attr == "Path" \
                and isinstance(func.value, ast.Name) and func.value.id in self.pathlib_mods:
            parts = node.args
        if parts is None:
            return None
        pieces = []
        for a in parts:
            v = self.resolve(a)
            if v is _DYN:
                return _DYN
            pieces.append(v)
        return os.path.join(*pieces)

    def is_path_expr(self, node: ast.AST) -> bool:
        """是否为 Path 对象构造/拼接表达式（用于识别 path_vars 与实例方法）。"""
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return True
        if isinstance(node, ast.Call):
            if self._join_args(node) is not None:
                return True
        return False

    def resolve_prefix(self, node: ast.AST) -> str | None:
        """动态表达式可确定的绝对目录前缀；无法确定时返回 None。"""
        if isinstance(node, ast.JoinedStr):
            pieces: list[str] = []
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    pieces.append(value.value)
                else:
                    break
            literal = "".join(pieces)
            if not literal:
                return None
            if not literal.endswith(("/", "\\")):
                literal = os.path.dirname(literal)
            return self._normalize_prefix(literal)

        if isinstance(node, ast.Name):
            return self.name_prefix(node.id)

        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            left = self.resolve(node.left)
            if left is _DYN:
                return self.resolve_prefix(node.left)
            return self._normalize_prefix(left)

        if isinstance(node, ast.Call):
            func = node.func
            args = None
            if isinstance(func, ast.Attribute) and func.attr == "join":
                args = node.args
            elif isinstance(func, ast.Name) and func.id in self.path_names:
                args = node.args
            elif (
                isinstance(func, ast.Attribute)
                and func.attr == "Path"
                and isinstance(func.value, ast.Name)
                and func.value.id in self.pathlib_mods
            ):
                args = node.args
            if args is None:
                return None
            pieces: list[str] = []
            for arg in args:
                value = self.resolve(arg)
                if value is _DYN:
                    break
                pieces.append(value)
            if not pieces:
                return None
            return self._normalize_prefix(os.path.join(*pieces))
        return None

    def _normalize_prefix(self, value: str) -> str | None:
        if not value or ".." in value or "*" in value or "?" in value:
            return None
        return _resolve_py_path(value, self.cwd)

    # ── Pass 2：符号表 ──────────────────────────────────────────

    def collect_symbols(self, tree) -> None:
        """建立按作用域分层的符号表。

        每个赋值记录到它真正所属的命名空间（模块 / 函数 / lambda / 推导式 /
        类体），名字在局部作用域里被绑定时就按局部绑定解析，不再套用模块级
        同名常量；模块级别处的名字不受任何函数内部同名变量影响。
        """
        owner: dict[int, _Scope] = {}
        assigns: list[ast.AST] = []
        builder = _ScopeBuilder(owner, assigns)
        builder.visit(tree)
        self.owner = owner
        self.module = builder.module
        for node in sorted(assigns, key=lambda n: (n.lineno, n.col_offset)):
            self.current_line = node.lineno
            self.current_scope = owner.get(id(node), self.module)
            if isinstance(node, ast.Assign) and node.value is not None:
                self._record(node.value, node.targets, node.lineno)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                self._record(node.value, [node.target], node.lineno)
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
                # 拼接改写后不可静态解析
                scope = self.current_scope
                scope.assignments.setdefault(node.target.id, []).append(
                    (node.lineno, _DYN, None, False))
        self.current_scope = None

    def _record(self, value: ast.AST, targets: list, line: int) -> None:
        resolved = self.resolve(value)
        prefix = self.resolve_prefix(value) if resolved is _DYN else None
        is_path = self.is_path_expr(value)
        scope = self.current_scope or self.module
        for tgt in targets:
            names = _target_names(tgt)
            for name in names:
                scope.assignments.setdefault(name, []).append(
                    (line, resolved, prefix, is_path))

    # ── Pass 3：调用扫描 ────────────────────────────────────────

    def emit(self, op: str, op_name: str, node: ast.AST, value: object) -> None:
        self.target_index += 1
        raw = ast.get_source_segment(self.code, node) or ast.unparse(node)
        if value is _DYN:
            prefix = self.resolve_prefix(node)
            self.targets.append(self._make_target(
                op, op_name, node, raw, resolved=None, static_prefix=prefix,
            ))
        else:
            resolved = _resolve_py_path(value, self.cwd)
            self.targets.append(self._make_target(
                op, op_name, node, raw, resolved=resolved, static_prefix=None,
            ))

    def _make_target(self, op: str, op_name: str, node: ast.AST, raw: str,
                     *, resolved: str | None, static_prefix: str | None) -> PathTarget:
        verb = "删除" if op == "delete" else "写入"
        target_index = self.target_index
        source = f"line {getattr(node, 'lineno', 0)}"
        if resolved:
            display = f"{verb} {resolved}"
            parent = os.path.dirname(resolved) or resolved
            suggested = {
                "type": "prefix",
                "value": parent,
                "display": f"以 {parent} 开头",
            }
        elif static_prefix:
            display = f"{verb} {static_prefix} 下的文件（文件名运行时确定）"
            suggested = {
                "type": "prefix",
                "value": static_prefix,
                "display": f"以 {static_prefix} 开头",
            }
        else:
            short = raw if len(raw) <= 80 else raw[:77] + "..."
            display = f"{verb}运行时确定的路径（{short}；无法静态解析）"
            suggested = None
        return PathTarget(
            op=op,
            raw=raw,
            op_name=op_name,
            resolved=resolved,
            static_prefix=static_prefix,
            display=display,
            source=source,
            code_hash=self.code_hash,
            target_index=target_index,
            suggested_rule=suggested,
        )

    def _mode(self, node: ast.Call):
        """open/Path.open 的 mode 参数 → 字面量 str | _READ | _DYN。"""
        for kw in node.keywords:
            if kw.arg == "mode":
                v = kw.value
                return v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else _DYN
        if len(node.args) >= 2:
            v = node.args[1]
            return v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else _DYN
        return _READ

    def _is_write_mode(self, mode: object) -> bool:
        if mode is _READ:
            return False
        if mode is _DYN:
            return True
        return any(ch in mode for ch in _OPEN_WRITE_CHARS)

    def _base_path(self, node: ast.AST):
        """Path 构造/拼接表达式 → 解析值（str | _DYN）；非 Path 表达式 → None。"""
        if not self.is_path_expr(node):
            return None
        return self.resolve(node)

    def scan_calls(self, tree) -> None:
        # 按源码顺序扫描：先按行号排好，扫描每个调用前把 current_line 推进到
        # 该行，符号表才会返回"此刻"的值（而不是文件末尾最后一次赋值）。
        calls = sorted(
            (n for n in ast.walk(tree) if isinstance(n, ast.Call)),
            key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0)),
        )
        for node in calls:
            self.current_line = getattr(node, "lineno", 0)
            # 调用所属命名空间：变量解析要从这里沿作用域链上溯
            self.current_scope = self.owner.get(id(node), self.module)
            func = node.func

            # 内置 open(path, mode)
            if isinstance(func, ast.Name) and func.id == "open":
                arg0 = node.args[0] if node.args else None
                if arg0 is not None and self._is_write_mode(self._mode(node)):
                    self.emit(OP_WRITE, "open", arg0, self.resolve(arg0))
                continue

            if not isinstance(func, ast.Attribute):
                continue
            attr = func.attr
            obj = func.value

            # os.*
            if isinstance(obj, ast.Name) and obj.id in self.os_names:
                if attr in _OS_DELETE_ATTRS and node.args:
                    self.emit(OP_DELETE, f"os.{attr}", node.args[0], self.resolve(node.args[0]))
                elif attr in _OS_MKDIR_ATTRS and node.args:
                    self.emit(OP_WRITE, f"os.{attr}", node.args[0], self.resolve(node.args[0]))
                elif attr in _OS_RENAME_ATTRS:
                    if node.args:
                        self.emit(OP_DELETE, f"os.{attr}", node.args[0], self.resolve(node.args[0]))
                    if len(node.args) >= 2:
                        self.emit(OP_WRITE, f"os.{attr}", node.args[1], self.resolve(node.args[1]))
                continue

            # shutil.*
            if isinstance(obj, ast.Name) and obj.id in self.shutil_names:
                if attr in _SHUTIL_DELETE_ATTRS and node.args:
                    self.emit(OP_DELETE, f"shutil.{attr}", node.args[0], self.resolve(node.args[0]))
                elif attr in _SHUTIL_MOVE_ATTRS:
                    if node.args:
                        self.emit(OP_DELETE, f"shutil.{attr}", node.args[0], self.resolve(node.args[0]))
                    if len(node.args) >= 2:
                        self.emit(OP_WRITE, f"shutil.{attr}", node.args[1], self.resolve(node.args[1]))
                elif attr in _SHUTIL_WRITE_ATTRS and node.args:
                    self.emit(OP_WRITE, f"shutil.{attr}", node.args[-1], self.resolve(node.args[-1]))
                continue

            # Path(...).method(...)
            base = self._base_path(obj)
            if base is not None:
                if attr in _PATH_DELETE_ATTRS:
                    self.emit(OP_DELETE, f"Path.{attr}", obj, base)
                elif attr in _PATH_WRITE_ATTRS:
                    self.emit(OP_WRITE, f"Path.{attr}", obj, base)
                elif attr in _PATH_RENAME_ATTRS:
                    self.emit(OP_DELETE, f"Path.{attr}", obj, base)
                    if node.args:
                        self.emit(OP_WRITE, f"Path.{attr}", node.args[0], self.resolve(node.args[0]))
                elif attr == "open" and self._is_write_mode(self._mode(node)):
                    self.emit(OP_WRITE, "Path.open", obj, base)
                continue

            # p.write_text(...)（p 是前面赋值为 Path 的变量，可能在函数内）
            if isinstance(obj, ast.Name) and self._binding(obj.id)[2]:
                base = self.name_value(obj.id)
                if attr in _PATH_DELETE_ATTRS:
                    self.emit(OP_DELETE, "Path." + attr, obj, base)
                elif attr in _PATH_WRITE_ATTRS:
                    self.emit(OP_WRITE, "Path." + attr, obj, base)
                elif attr in _PATH_RENAME_ATTRS:
                    self.emit(OP_DELETE, "Path." + attr, obj, base)
                    if node.args:
                        self.emit(OP_WRITE, "Path." + attr, node.args[0], self.resolve(node.args[0]))
                elif attr == "open" and self._is_write_mode(self._mode(node)):
                    self.emit(OP_WRITE, "Path.open", obj, base)


class _Scope:
    """一个命名空间（模块 / 函数 / lambda / 推导式 / 类体）。

    查找名字时沿 ``parent`` 逐层上溯：函数内的参数与局部赋值只会遮蔽
    该函数内部，不影响模块级别处的同名常量。
    """

    __slots__ = ("parent", "assignments", "params")

    def __init__(self, parent: "_Scope | None") -> None:
        self.parent = parent
        self.assignments: dict[str, list[tuple[int, object, str | None, bool]]] = {}
        self.params: set[str] = set()


class _ScopeBuilder(ast.NodeVisitor):
    """建作用域树，并记录每个节点归属的作用域（``owner[id(node)]``）。"""

    def __init__(self, owner: dict[int, _Scope], assigns: list[ast.AST]) -> None:
        self.module = _Scope(None)
        self.owner = owner
        self.assigns = assigns
        self._scope = self.module
        self._in_class = 0

    def visit(self, node):
        self.owner[id(node)] = self._scope
        return super().visit(node)

    # ── 作用域边界 ──────────────────────────────────────────────

    def _visit_defaults(self, args: ast.arguments) -> None:
        """默认值与注解在外层作用域求值。"""
        for node in list(args.defaults) + [d for d in args.kw_defaults if d is not None]:
            self.visit(node)
        for arg in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
            if arg.annotation is not None:
                self.visit(arg.annotation)

    def _collect_params(self, args: ast.arguments, scope: _Scope) -> None:
        for arg in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
            scope.params.add(arg.arg)
        for arg in (args.vararg, args.kwarg):
            if arg is not None:
                scope.params.add(arg.arg)

    def _enter_function(self, node) -> None:
        for decorator in getattr(node, "decorator_list", []):
            self.visit(decorator)
        for arg in getattr(node, "type_params", []):
            self.visit(arg)
        self._visit_defaults(node.args)
        outer = self._scope
        # 方法里的名字不走类体命名空间（Python 直接跳到类外的外层作用域）
        parent = outer.parent if self._in_class and outer.parent is not None else outer
        scope = _Scope(parent)
        self._collect_params(node.args, scope)
        self._scope = scope
        if isinstance(node, ast.Lambda):
            self.visit(node.body)
        else:
            for stmt in node.body:
                self.visit(stmt)
        self._scope = outer

    def visit_FunctionDef(self, node) -> None:  # noqa: N802 —— ast 约定
        self._enter_function(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node) -> None:  # noqa: N802
        self._enter_function(node)

    def visit_ClassDef(self, node) -> None:  # noqa: N802
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword.value)
        for decorator in node.decorator_list:
            self.visit(decorator)
        outer = self._scope
        self._scope = _Scope(outer)
        self._in_class += 1
        for stmt in node.body:
            self.visit(stmt)
        self._in_class -= 1
        self._scope = outer

    def _note_comprehension(self, node) -> None:
        """推导式有自己的作用域：循环变量当作未知值（同函数参数）。"""
        # 最外层可迭代表达式在外层作用域求值
        self.visit(node.generators[0].iter)
        outer = self._scope
        scope = _Scope(outer)
        for index, gen in enumerate(node.generators):
            for name in _target_names(gen.target):
                scope.params.add(name)
            if index:
                self._scope = scope
                self.visit(gen.iter)
        self._scope = scope
        for gen in node.generators:
            if gen.ifs:
                for cond in gen.ifs:
                    self.visit(cond)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)
        self._scope = outer

    visit_ListComp = _note_comprehension
    visit_SetComp = _note_comprehension
    visit_DictComp = _note_comprehension
    visit_GeneratorExp = _note_comprehension

    # ── 赋值 ────────────────────────────────────────────────────

    def _note_assign(self, node) -> None:
        self.assigns.append(node)
        # 右侧可能含 lambda / 推导式：必须继续下降，否则它们的参数收集不到
        self.generic_visit(node)

    visit_Assign = _note_assign
    visit_AnnAssign = _note_assign
    visit_AugAssign = _note_assign


def _target_names(target: ast.AST) -> list[str]:
    """赋值/推导式目标里的名字（含元组/解包）。"""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [n for elt in target.elts for n in _target_names(elt)]
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    return []


def _assign_names(node: ast.AST) -> list[str]:
    """赋值语句被赋值的变量名（含元组/解包目标）。"""
    targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
    return [name for t in targets for name in _target_names(t)]


def collect_python_targets(code: str, cwd: str) -> list[PathTarget]:
    """AST 收集 python 代码中的写/删目标（语法错误返回空列表）。"""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    os_names, shutil_names, path_names, pathlib_mods = _collect_aliases(tree)
    collector = _Collector(code, cwd, os_names, shutil_names, path_names, pathlib_mods)
    collector.collect_symbols(tree)
    collector.scan_calls(tree)
    return collector.targets
