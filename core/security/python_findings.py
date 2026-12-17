"""python 代码静态证据：动态执行与 shell 逃逸的 AST 扫描。

原先住在 ``core/tools/python.py``。判定属于权限子系统，工具只负责把代码文本交进来；
搬到这里后 ``ToolGate.script_intent`` 能在同一处算完目标与证据。

用 AST 而非正则：字符串拼接/别名/动态 getattr 都无法绕过。
注意：这是护栏而非沙箱——有意的全面绕过（如 sys._getframe / marshal 构造）
无法完全阻止，目标是挡住 agent 在提示注入下随手写出的常见逃逸写法。
"""

from __future__ import annotations

import ast

_DENY_DIRECT_CALLS = {"eval", "exec", "compile", "__import__"}
_OS_SHELL_ATTRS = {"system", "popen"}  # os.system / os.popen 必然拉起 shell
_SUBPROCESS_CALLS = {
    "Popen", "call", "run", "check_call", "check_output",
    "getoutput", "getstatusoutput",
}
_IMPORTLIB_DENY = {"import_module"}
# 危险模块 → 需拦截的方法：import os as o / builtins.eval / importlib.import_module
_DANGEROUS_MODULES = {
    "os": _OS_SHELL_ATTRS,
    "subprocess": _SUBPROCESS_CALLS,
    "builtins": _DENY_DIRECT_CALLS,
    "importlib": _IMPORTLIB_DENY,
}
# 无需显式 import 即存在的全局名（__builtins__ 是内建全局）
_ALWAYS_DANGEROUS = {"__builtins__"}
_SHELL_TOKENS = ("bash", "pwsh", "powershell")

# 敏感模块导入：注册表 / 外部 DLL / 网络访问走权限判定（不直接放行）。
_SENSITIVE_IMPORT_MODULES = frozenset({"winreg", "ctypes", "socket", "requests"})
_SENSITIVE_IMPORT_PREFIXES = ("urllib.request", "http.client")
_SENSITIVE_IMPORT_FROM = {
    "urllib": {"request"},
    "http": {"client"},
}

# subprocess 直接拉起系统管理命令（非 shell 字符串时也识别）。
_SENSITIVE_SUBPROCESS_HEADS = frozenset({
    "reg", "regedit", "schtasks", "sc", "net", "icacls", "cacls", "takeown",
    "attrib", "wmic", "regsvr32", "rundll32", "mshta", "certutil", "bitsadmin",
    "cmd", "powershell", "pwsh", "bash", "sh",
})


def _is_sensitive_module_name(name: str) -> bool:
    name = name or ""
    return (
        name in _SENSITIVE_IMPORT_MODULES
        or name in _SENSITIVE_IMPORT_PREFIXES
        or any(name.startswith(prefix + ".") for prefix in _SENSITIVE_IMPORT_PREFIXES)
    )


def _sensitive_import_reason(code: str) -> str | None:
    """导入注册表 / DLL / 网络模块 → 返回证据，交由判定器结合用户意图裁决。"""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_sensitive_module_name(alias.name):
                    return f"导入了敏感模块 {alias.name}（系统/网络访问）"
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if _is_sensitive_module_name(module):
                return f"导入了敏感模块 {module}（系统/网络访问）"
            targets = _SENSITIVE_IMPORT_FROM.get(module)
            if targets:
                for alias in node.names:
                    if alias.name in targets:
                        return f"导入了敏感模块 {module}.{alias.name}（系统/网络访问）"
    return None


def _subprocess_executable(node: ast.Call) -> str:
    """提取 subprocess 首参里的可执行文件名（支持字符串与 list/tuple 字面量）。"""
    if not node.args:
        return ""
    arg = node.args[0]
    if isinstance(arg, (ast.List, ast.Tuple)) and arg.elts:
        arg = arg.elts[0]
    if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
        return ""
    words = arg.value.strip().split()
    if not words:
        return ""
    head = words[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    return head[:-4] if head.endswith(".exe") else head


def analyze_python_code(code: str) -> list[dict]:
    """AST 静态分析：动态执行与 shell 逃逸转为判定证据（设计 §3.3.2）。

    原 deny 拦截已移除——命中项作为 static_findings 交给 lite 判定器
    （constraints 的 python-dynamic-exec 引导拒绝）。语法错误不再作为安全证据
    （代码自然执行失败）。
    """
    try:
        ast.parse(code)
    except SyntaxError:
        return []
    reason = find_dynamic_exec(code)
    if reason:
        return [{"id": "python-dynamic-exec", "evidence": reason}]
    sensitive = _sensitive_import_reason(code)
    if sensitive:
        return [{"id": "python-sensitive-import", "evidence": sensitive}]
    return []


def find_dynamic_exec(code: str) -> str | None:
    """AST 扫描动态执行 / shell 逃逸写法。Returns: 命中原因；None 表示未命中。"""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return f"无法解析代码（语法错误）：{e}"

    # Pass 1: 收集危险模块别名与危险局部名
    #   import os as o        → aliases["os"] = {"o"}
    #   from builtins import eval → dangerous_locals = {"eval"}
    aliases: dict[str, set[str]] = {mod: set() for mod in _DANGEROUS_MODULES}
    dangerous_locals: set[str] = set()
    import_module_locals: set[str] = set()
    local_sources: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in _DANGEROUS_MODULES:
                    aliases[alias.name].add(alias.asname or alias.name)
                elif alias.name == "__builtins__":
                    aliases["builtins"].add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module in _DANGEROUS_MODULES:
                for alias in node.names:
                    # 星号导入本身只是命名空间问题，不单独拒绝；
                    # 但需把危险名一并登记，后续调用照常拦截。
                    if alias.name == "*":
                        dangerous_locals.update(_DANGEROUS_MODULES[node.module])
                        if node.module == "importlib":
                            import_module_locals.add("import_module")
                            local_sources["import_module"] = "importlib"
                        continue
                    if alias.name in _DANGEROUS_MODULES[node.module]:
                        name = alias.asname or alias.name
                        # 同名来自不同模块时绑定不确定，撤销 import_module 放行
                        if name in local_sources and local_sources[name] != node.module:
                            import_module_locals.discard(name)
                        local_sources[name] = node.module
                        dangerous_locals.add(name)
                        if node.module == "importlib" and alias.name == "import_module":
                            import_module_locals.add(name)

    # Pass 1.5: 记录同名重新绑定（赋值/定义/循环/参数等）。
    # 名字一旦被重新绑定，就不再信任“它一定来自 importlib”。
    rebound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            rebound.add(node.id)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if isinstance(node.value, ast.Name):
                rebound.add(node.value.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            rebound.add(node.name)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            rebound.add(node.name)
        elif isinstance(node, ast.arg):
            rebound.add(node.arg)

    def _string_literals(node: ast.AST) -> list[str]:
        """收集表达式树内所有常量字符串（含 f-string 的常量片段）。"""
        return [
            sub.value for sub in ast.walk(node)
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str)
        ]

    def _static_import_module(call: ast.Call) -> bool:
        """import_module('<字面量>') 且根模块非危险 → 等价于静态 import，放行。

        模块名由变量/表达式拼出时无法静态审计，仍按动态执行处理。
        """
        if not call.args:
            return False
        arg = call.args[0]
        if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
            return False
        return arg.value.split(".", 1)[0] not in _DANGEROUS_MODULES

    def _deny_msg(mod: str, attr: str) -> str:
        if mod == "builtins":
            return f"{mod}.{attr}() 动态代码执行被禁止"
        return f"{mod}.{attr}() 被禁止，请改用 bash/pwsh 工具"

    # Pass 2: 检查所有函数调用
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func

        if isinstance(func, ast.Name):
            if func.id in _DENY_DIRECT_CALLS:
                return f"{func.id}() 动态代码执行被禁止"
            if func.id in dangerous_locals:
                if (
                    func.id in import_module_locals
                    and func.id not in rebound
                    and _static_import_module(node)
                ):
                    continue
                return f"{func.id}()（shell/子进程/动态执行入口）被禁止，请改用 bash/pwsh 工具"
            # getattr(os, "system") / getattr(builtins, "eval") 动态取模块方法
            if func.id == "getattr" and node.args:
                target = node.args[0]
                if isinstance(target, ast.Name) and (
                    target.id in _ALWAYS_DANGEROUS
                    or any(target.id in aliases[mod] for mod in _DANGEROUS_MODULES)
                ):
                    return "getattr() 动态访问危险模块方法被禁止"

        elif isinstance(func, ast.Attribute):
            attr = func.attr
            obj = func.value
            if isinstance(obj, ast.Name):
                obj_id = obj.id
                # __builtins__.eval(...) / __builtins__["eval"] 未显式 import
                if obj_id in _ALWAYS_DANGEROUS and attr in _DENY_DIRECT_CALLS:
                    return f"{obj_id}.{attr}() 动态代码执行被禁止"
                for mod, attrs in _DANGEROUS_MODULES.items():
                    if obj_id not in aliases[mod] or attr not in attrs:
                        continue
                    if mod == "subprocess":
                        shell_kw = [
                            kw for kw in node.keywords
                            if kw.arg == "shell"
                            and not (isinstance(kw.value, ast.Constant) and kw.value.value is False)
                        ]
                        if shell_kw:
                            return "subprocess 调用 shell=True 被禁止，请改用 bash/pwsh 工具"
                        strings = _string_literals(node)
                        if any(tok in s.lower() for s in strings for tok in _SHELL_TOKENS):
                            return f"subprocess 调用 {attr}() 指向 bash/pwsh 被禁止，请改用 bash/pwsh 工具"
                        head = _subprocess_executable(node)
                        if head in _SENSITIVE_SUBPROCESS_HEADS:
                            return f"subprocess 调用 {attr}() 指向系统管理命令 {head}，需要权限判定"
                        break  # subprocess 非 shell 调用放行
                    if (
                        mod == "importlib"
                        and obj_id not in rebound
                        and _static_import_module(node)
                    ):
                        continue  # 字面量导入普通模块，等价于静态 import
                    return _deny_msg(mod, attr)

        # globals()['eval'](...) / vars()['system'](...) / __builtins__['eval'](...)
        # 经全局字典动态取函数后调用
        if isinstance(func, ast.Subscript):
            sub_val = func.value
            resolved = (
                sub_val.id
                if isinstance(sub_val, ast.Name)
                else (
                    sub_val.func.id
                    if isinstance(sub_val, ast.Call) and isinstance(sub_val.func, ast.Name)
                    else None
                )
            )
            if resolved in ("globals", "vars", "locals", "__builtins__"):
                return "通过全局字典动态取函数调用被禁止"

    return None
