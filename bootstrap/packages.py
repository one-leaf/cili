"""依赖包自检与安装：pip 检查、导入探测、逐包镜像失败转移、环境损坏判定。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

from bootstrap import paths, settings

# 启动关键路径必须可导入的发行版：这些包损坏会让 main.py 启动到一半
# （import web.web_api / uvicorn）才抛 ModuleNotFoundError。每个启动都查，
# 故只取服务自身上必需的少量包；全量依赖探测只在异常修复时做（较慢）。
STARTUP_CRITICAL_DISTS = ("fastapi", "uvicorn", "httpx", "pydantic")


def version_tuple(version: str) -> tuple[int, ...]:
    """最低版本比较用的解析（转调 ``core.version.parse_version_prefix``）。

    只取开头的连续数字段：``2.0.0.post1`` → ``(2, 0, 0)``，``7.7.1rc1`` →
    ``(7, 7, 1)``。与升级包的 ``parse_version`` 不同——那里空段按 0 保留，
    用于严格比较。
    """
    from core.version import parse_version_prefix

    return parse_version_prefix(version)


def check_installed_packages() -> dict[str, str]:
    """Check which packages are installed in deps Python and return {name: version}."""
    try:
        # Use deps Python to check installed packages
        python_exe = paths.get_deps_python()
        # Pass environment with PYTHONNOUSERSITE to isolate from system Python
        env = os.environ.copy()
        env["PYTHONNOUSERSITE"] = "1"
        result = subprocess.run(
            [python_exe, "-c", """
import importlib.metadata
for dist in importlib.metadata.distributions():
    print(f"{dist.metadata['Name']}=={dist.version}")
"""],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
        if result.returncode != 0:
            return {}
        packages = {}
        for line in result.stdout.strip().split('\n'):
            if '==' in line:
                name, version = line.split('==', 1)
                packages[name.lower()] = version
        return packages
    except Exception:
        return {}


def load_requirements() -> list[str]:
    """Load dependency list from requirements.txt.

    Returns list of package specs (e.g. ["httpx", "uvicorn[standard]", ...]).
    Skips comments and blank lines.
    """
    req_path = os.path.join(paths.PROJECT_ROOT, "requirements.txt")
    if not os.path.exists(req_path):
        print(f"[setup] Error: requirements.txt not found at {req_path}", file=sys.stderr)
        return []
    packages = []
    with open(req_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            packages.append(line)
    return packages


def find_broken_packages(pip_exe: str) -> list[str]:
    """用 ``pip check`` 找出**装了但装坏了**的包（缺传递依赖 / 版本冲突）。

    为什么需要这一步：``check_installed_packages`` 只按**发行名**判断在不在，
    看不见「包在、但它要求的依赖不在」。典型症状是 ``import fastapi`` 直接抛
    ``ModuleNotFoundError: No module named 'annotated_doc'``（fastapi 0.14x 要求
    annotated-doc），而名字检查认为一切正常，于是永远不会自愈。

    返回有问题的包名列表（取 ``pip check`` 输出里被指向的那个包）。
    """
    try:
        env = os.environ.copy()
        env["PYTHONNOUSERSITE"] = "1"
        result = subprocess.run(
            [pip_exe, "check"],
            capture_output=True, text=True, timeout=120, env=env,
        )
    except Exception as e:
        print(f"[setup] pip check 失败（跳过一致性检查）: {e}")
        return []

    if result.returncode == 0:
        return []

    broken: list[str] = []
    for line in (result.stdout or "").splitlines():
        # 形如：
        #   fastapi 0.141.1 requires annotated-doc, which is not installed.
        #   pkg 1.0 has requirement x>=2, but you have x 1.0.
        m = re.match(r"^(\S+)\s+\S+\s+(?:requires|has requirement)\b", line.strip())
        if not m:
            continue
        name = m.group(1)
        if name and name not in broken:
            broken.append(name)
    return broken


IMPORT_PROBE_MARKER = "CILI_IMPORT_PROBE "
# 在 deps Python 子进程里真实 import 各发行版的顶层模块。顶层模块名通过
# importlib.metadata 的顶层模块→发行版映射取得；映射不到时退回规范化发行名。
IMPORT_PROBE_SCRIPT = """
import importlib
import importlib.metadata as md
import json

required = __REQUIRED__


def _norm(name):
    return name.lower().replace("-", "_").replace(".", "_")


module_owners = {}
by_dist = {}
try:
    for module, dists in md.packages_distributions().items():
        for dist in dists:
            module_owners.setdefault(module, []).append(dist)
            by_dist.setdefault(_norm(dist), []).append(module)
except Exception:
    module_owners = {}
    by_dist = {}

failures = []
for dist in required:
    modules = sorted(set(by_dist.get(_norm(dist), []))) or [dist.replace("-", "_")]
    for module in modules:
        try:
            importlib.import_module(module)
        except ModuleNotFoundError as exc:
            missing = exc.name or ""
            failures.append({
                "dist": dist,
                "module": module,
                "error": f"{type(exc).__name__}: {exc}",
                "missing_dist": (module_owners.get(missing) or [""])[0],
            })
        except Exception as exc:
            failures.append({
                "dist": dist,
                "module": module,
                "error": f"{type(exc).__name__}: {exc}",
            })
print(__MARKER__ + json.dumps(failures))
"""


def requirement_dist_names(required: list[str]) -> list[str]:
    """requirements 行 → 发行版名（去掉 extras、版本约束与环境标记）。"""
    names = []
    for spec in required:
        name = re.split(r"[\[=<>!~;\s]", spec, maxsplit=1)[0].strip()
        if name:
            names.append(name)
    return names


def requirement_min_version(requirement: str) -> tuple[int, ...] | None:
    """requirements 行 → 最低可接受版本（>= / == / ~= / >），无约束返回 None。

    仅用于判断「已装版本是否太旧需要升级」；``==`` 视为不低于该版本，
    已装更高时不降级。
    """
    match = re.search(r"(>=|==|~=|>)\s*([0-9][^,;\s]*)", requirement)
    if not match:
        return None
    return version_tuple(match.group(2)) or None


def find_broken_imports(dist_names: list[str]) -> list[dict]:
    """导入探测：找出 dist-info 完好、但模块文件损坏/丢失的包。

    ``check_installed_packages`` 只看发行名，``find_broken_packages`` 只看
    元数据。包目录被删或二进制扩展损坏时两者都认为正常，直到 import 时才抛
    ``ModuleNotFoundError`` / ``ImportError``——服务启动到一半直接异常退出。
    这里在 deps Python 子进程里真实 import，把这类「装了但导入不了」查出来。

    返回失败项列表（dist/module/error，ModuleNotFoundError 另带 missing_dist）；
    探测进程自身失败时返回空列表，不阻断启动。
    """
    names = [n for n in dist_names if n]
    if not names:
        return []
    script = (
        IMPORT_PROBE_SCRIPT
        .replace("__REQUIRED__", json.dumps(names))
        .replace("__MARKER__", json.dumps(IMPORT_PROBE_MARKER))
    )
    env = os.environ.copy()
    env["PYTHONNOUSERSITE"] = "1"
    # matplotlib 导入会写配置目录；固定到 deps 下，别碰用户目录
    env.setdefault("MPLCONFIGDIR", os.path.join(paths.DEPS_PYTHON_DIR, "matplotlib"))
    try:
        result = subprocess.run(
            [paths.get_deps_python(), "-c", script],
            capture_output=True, text=True, timeout=180, env=env,
        )
    except Exception as e:
        print(f"[setup] Import probe failed (skipped): {e}")
        return []
    if result.returncode != 0:
        stderr_lines = (result.stderr or "").strip().splitlines()
        detail = stderr_lines[-1] if stderr_lines else f"exit {result.returncode}"
        print(f"[setup] Import probe crashed (skipped): {detail[:200]}")
        return []
    for line in (result.stdout or "").splitlines():
        if line.startswith(IMPORT_PROBE_MARKER):
            try:
                data = json.loads(line[len(IMPORT_PROBE_MARKER):])
            except json.JSONDecodeError as e:
                print(f"[setup] Import probe result unreadable (skipped): {e}")
                return []
            return [item for item in data if isinstance(item, dict)]
    print("[setup] Import probe returned no result (skipped)")
    return []


def pip_install_one(
    pip_exe: str, pkg: str, pip_mirrors: list[str], start_idx: int,
    extra_args: tuple[str, ...] = (),
) -> tuple[bool, int]:
    """装一个包，按 mirror 顺序失败转移。返回 (是否成功, 最终用的 mirror 下标)。"""
    idx = start_idx
    while idx < len(pip_mirrors):
        mirror = pip_mirrors[idx]
        mirror_name = mirror or "PyPI official"
        print(f"[setup] Installing {pkg} from {mirror_name}...")
        cmd = [pip_exe, "install", "--disable-pip-version-check"]
        if mirror:
            cmd += ["-i", mirror]
        cmd += list(extra_args)
        cmd.append(pkg)
        try:
            # Pass environment with PYTHONNOUSERSITE to isolate from system Python
            env = os.environ.copy()
            env["PYTHONNOUSERSITE"] = "1"
            result = subprocess.run(cmd, timeout=300, env=env)
            if result.returncode == 0:
                return True, idx
            print(f"[setup] Failed with {mirror_name}")
        except Exception as e:
            print(f"[setup] Failed with {mirror_name}: {e}")

        idx += 1
        if idx < len(pip_mirrors):
            print("[setup] Trying next mirror...")
    return False, idx


class EnvironmentBrokenError(RuntimeError):
    """managed Python 环境损坏到自动修复无效。

    携带仍无法导入的包清单；由 ``main()`` 决定交给启动器重建还是提示人工处理。
    """

    def __init__(self, failures: list[dict]):
        super().__init__("managed Python environment is broken")
        self.failures = failures


def install_packages(
    pip_mirrors: list[str] | None = None, deep: bool = False
) -> tuple[bool, bool]:
    """Install only missing dependencies in the venv, with mirror failover.

    Args:
        deep: 启动异常后的修复模式。为 True 时对所有 requirements 发行版做
            导入探测（较慢，约数秒），否则只探测启动关键路径上的少量包。

    Raises:
        EnvironmentBrokenError: 启动关键包逐包强制重装后仍无法导入。

    Returns:
        (success, installed_new): whether installation succeeded, and whether new packages were installed
    """
    if pip_mirrors is None:
        pip_mirrors = [""]

    # Load dependencies from requirements.txt
    required = load_requirements()
    if not required:
        print("[setup] Error: no dependencies loaded from requirements.txt", file=sys.stderr)
        return False, False

    pip_exe = os.path.join(paths.DEPS_PYTHON_SCRIPTS, "pip.exe")
    installed = check_installed_packages()

    # Find missing or too-old packages
    missing = []
    outdated: set[str] = set()
    for pkg in required:
        # 去掉 extras 与版本/环境标记（playwright>=1.62.0 → playwright）
        names = requirement_dist_names([pkg])
        base_name = names[0] if names else pkg
        # Normalize: PEP 503 says - and _ are equivalent
        normalized = base_name.lower().replace('-', '_')

        # Check if any installed package matches (normalized comparison)
        installed_version = ""
        for installed_name, version in installed.items():
            inst_normalized = installed_name.lower().replace('-', '_')
            if inst_normalized == normalized:
                installed_version = version
                break

        if not installed_version:
            missing.append(pkg)
            continue

        # 名字在 ≠ 版本够：requirements 声明了版本下限/精确版本时，旧版也升级
        min_version = requirement_min_version(pkg)
        if min_version and version_tuple(installed_version) < min_version:
            print(
                f"[setup] {base_name} {installed_version} is older than "
                f"required ({pkg}); upgrading"
            )
            missing.append(pkg)
            outdated.add(pkg)

    if not missing:
        # 名字齐全 ≠ 装得好，两道检查：
        # 1) pip check：依赖元数据不一致（缺传递依赖 / 版本冲突）
        # 2) 导入探测：元数据完好但模块文件损坏/被删（pip check 看不出来）
        current_mirror_idx = 0
        repaired = False

        broken = find_broken_packages(pip_exe)
        if broken:
            print(f"[setup] Detected {len(broken)} package(s) with broken dependencies: {', '.join(broken)}")
            print("[setup] Repairing (reinstall with dependencies)...")
            for name in broken:
                ok, current_mirror_idx = pip_install_one(
                    pip_exe, name, pip_mirrors, current_mirror_idx
                )
                if not ok:
                    print(f"[setup] Error: all mirrors failed for {name}")
                    return False, False
            repaired = True

        probe_dists = requirement_dist_names(required) if deep else list(STARTUP_CRITICAL_DISTS)
        broken_imports = find_broken_imports(probe_dists)
        remaining_imports: list[dict] = []
        if broken_imports:
            # 重装失败项自身；ModuleNotFoundError 还要修提供该缺失模块的发行版
            # （如 pydantic 导入时发现 pydantic_core 的扩展损坏）
            names: list[str] = []
            for item in broken_imports:
                for candidate in (item.get("dist"), item.get("missing_dist")):
                    if candidate and candidate not in names:
                        names.append(str(candidate))
            detail = "; ".join(
                f"{item.get('module')} ({item.get('dist')}: {item.get('error')})"
                for item in broken_imports
            )
            print(f"[setup] Detected {len(names)} package(s) with broken imports: {', '.join(names)}")
            print(f"[setup] Details: {detail}")
            print("[setup] Repairing (force reinstall)...")
            for name in names:
                ok, current_mirror_idx = pip_install_one(
                    pip_exe, name, pip_mirrors, current_mirror_idx,
                    # --no-cache-dir：pip 缓存里的 wheel 本身损坏时，普通重装只会
                    # 原样再解压一份坏文件
                    extra_args=("--force-reinstall", "--no-deps", "--no-cache-dir"),
                )
                if not ok:
                    print(f"[setup] Error: all mirrors failed for {name}")
                    return False, False
            repaired = True
            remaining_imports = find_broken_imports(probe_dists)

        if remaining_imports:
            # 逐包重装仍导入失败：启动关键包坏掉意味着服务无法启动，报环境损坏
            # 交由启动器重建；仅可选包失败则告警继续（可能是该环境下的正常限制）。
            critical = {d.lower().replace("-", "_") for d in STARTUP_CRITICAL_DISTS}
            failing = {
                str(item.get("dist") or "").lower().replace("-", "_")
                for item in remaining_imports
            }
            detail = "; ".join(
                f"{item.get('module')} ({item.get('dist')}: {item.get('error')})"
                for item in remaining_imports
            )
            if failing & critical:
                if not paths.running_in_deps:
                    # 服务实际跑在当前解释器上（缺关键包时已在 ensure_runtime
                    # 切到 deps Python）：managed 工具环境损坏只影响 shell 里的
                    # Python 调用，不应阻断服务启动
                    print(f"[setup] Warning: managed Python env is broken; "
                          f"running Python via shell may fail: {detail}")
                    return True, False
                # 运行在 deps Python 上：环境无法自愈，交启动器重建
                raise EnvironmentBrokenError(remaining_imports)
            # 仅可选包仍失败：告警但不阻断启动，也不重启（避免修复循环）
            print(f"[setup] Warning: imports still failing after reinstall: {detail}")
            return True, False

        if not missing:
            if not repaired:
                print("[setup] All packages OK.")
                return True, False
            settings.save_pip_mirror(pip_mirrors[min(current_mirror_idx, len(pip_mirrors) - 1)])
            print("[setup] Broken packages repaired.")
            return True, True  # 装过东西 → 让调用方重启进程，确保干净解释器

    print(f"[setup] Missing {len(missing)} package(s): {', '.join(missing)}")
    print("[setup] Installing...")

    current_mirror_idx = 0
    installed_any = False
    for pkg in missing:
        ok, final_idx = pip_install_one(
            pip_exe, pkg, pip_mirrors, current_mirror_idx
        )
        if not ok:
            # final_idx 已走到镜像列表末尾，不能沿用给下一个包——否则后续包
            # 会从「末尾」开始、一个镜像都不尝试。只在成功时更新工作镜像。
            if pkg in outdated:
                print(
                    f"[setup] Warning: failed to upgrade {pkg}; "
                    f"continuing with the installed version"
                )
                continue
            print(f"[setup] Error: all mirrors failed for {pkg}")
            return False, False
        installed_any = True
        current_mirror_idx = final_idx

    if not installed_any:
        print("[setup] Package upgrades failed; keeping current versions.")
        return True, False
    # Save the working mirror to config
    settings.save_pip_mirror(pip_mirrors[min(current_mirror_idx, len(pip_mirrors) - 1)])
    print("[setup] All packages installed.")
    return True, True  # 安装了新包
