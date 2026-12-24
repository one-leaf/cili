"""Git Bash 与便携版 PowerShell 7 的探测 / 下载 / 安装。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import zipfile

from bootstrap import deps_python, packages, paths

DEPS_GIT_BASH = os.path.join(paths.DEPS_DIR, "git", "bin", "bash.exe")
DEPS_PWSH_DIR = os.path.join(paths.DEPS_DIR, "pwsh")
DEPS_PWSH = os.path.join(DEPS_PWSH_DIR, "pwsh.exe")
PWSH_VERSION = "7.6.11"   # 兜底下载用的 LTS 版本（支持到 2028-11）；镜像索引能解析时以实际版本为准
PWSH_ZIP = f"PowerShell-{PWSH_VERSION}-win-x64.zip"
PWSH_GITHUB_URL = (
    f"https://github.com/PowerShell/PowerShell/releases/download/v{PWSH_VERSION}/{PWSH_ZIP}"
)
# github-release 镜像只同步最新版本目录、不留历史版本，钉死版本号会随上游发版 404。
# 启动时先从索引页解析出实际文件名（resolve_pwsh_download），失败再用钉住版本的代理链兜底。
PWSH_MIRROR_INDEX = [
    "https://mirrors.tuna.tsinghua.edu.cn/github-release/PowerShell/PowerShell/LatestRelease/",
    "https://mirrors.nju.edu.cn/github-release/PowerShell/PowerShell/LatestRelease/",
    "https://mirrors.bfsu.edu.cn/github-release/PowerShell/PowerShell/LatestRelease/",
]
PWSH_FALLBACK_URLS = [
    f"https://gh-proxy.com/{PWSH_GITHUB_URL}",
    f"https://ghfast.top/{PWSH_GITHUB_URL}",
    f"https://ghproxy.net/{PWSH_GITHUB_URL}",
    PWSH_GITHUB_URL,
]


def find_system_git_bash() -> str | None:
    """在系统中探测 Git Bash 的 bash.exe（避免误用 WSL 的 bash.exe）。

    探测顺序：PATH 上的 git 反推 → 常见安装目录（Program Files / LocalAppData）。
    """
    candidates: list[str] = []

    # 1) 从 PATH 上的 git 反推 bash.exe（如 C:\Program Files\Git\cmd\git.exe -> ...\Git\bin\bash.exe）
    git_path = shutil.which("git")
    if git_path:
        git_dir = os.path.dirname(os.path.dirname(git_path))
        candidates.append(os.path.join(git_dir, "bin", "bash.exe"))
        candidates.append(os.path.join(git_dir, "usr", "bin", "bash.exe"))

    # 2) 常见安装目录
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local_appdata = os.environ.get("LOCALAPPDATA", "")
    for root in (program_files, program_files_x86):
        candidates.append(os.path.join(root, "Git", "bin", "bash.exe"))
    if local_appdata:
        candidates.append(os.path.join(local_appdata, "Programs", "Git", "bin", "bash.exe"))

    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def init_git_bash() -> bool:
    """Check Git Bash availability: deps dir first, then system Git Bash fallback.

    Returns True if bash found, False otherwise (triggers exit).
    """
    # Check deps directory
    if os.path.isfile(DEPS_GIT_BASH):
        os.environ["GIT_BASH_PATH"] = DEPS_GIT_BASH
        print(f"[setup] Git Bash from deps: {DEPS_GIT_BASH}")
        return True

    # 系统 Git Bash fallback（start.ps1 注入的 deps 不存在时，直接 `python main.py` 也能用）
    system_bash = find_system_git_bash()
    if system_bash:
        os.environ["GIT_BASH_PATH"] = system_bash
        print(f"[setup] Git Bash from system: {system_bash}")
        return True

    # Not found - fatal error (should have been downloaded by start.ps1)
    print("[setup] FATAL: Git Bash not found (deps or system)!")
    print("[setup] Please use start.cmd to start Cili Agent, which will auto-download Git Bash.")
    return False


def init_pwsh() -> None:
    """优先使用 start.ps1 部署的便携版 PowerShell 7。

    _find_pwsh() 自身也会检查 deps 目录；这里提前设置环境变量，让子进程
    与启动日志都明确当前运行时。便携版缺失时不阻断启动，回退系统 PowerShell。
    """
    if os.path.isfile(DEPS_PWSH):
        os.environ["PWSH_PATH"] = DEPS_PWSH
        print(f"[setup] PowerShell 7 from deps: {DEPS_PWSH}")
        return
    print("[setup] Warning: portable PowerShell 7 not found; "
          "the pwsh tool will fall back to system PowerShell.")


def ensure_pwsh() -> bool:
    """确保便携版 PowerShell 7 存在（软依赖，失败不阻断启动）。"""
    version_file = os.path.join(DEPS_PWSH_DIR, "VERSION")
    if os.path.isfile(DEPS_PWSH):
        try:
            with open(version_file, "r", encoding="ascii") as f:
                installed = f.read().strip()
        except OSError:
            installed = ""
        installed_ver = packages.version_tuple(installed)
        if installed_ver and installed_ver >= packages.version_tuple(PWSH_VERSION):
            print(f"[setup] Using existing portable PowerShell {installed}: {DEPS_PWSH_DIR}")
            return True
        print(f"[setup] Portable PowerShell is outdated/broken, reinstalling: {DEPS_PWSH_DIR}")
        shutil.rmtree(DEPS_PWSH_DIR, ignore_errors=True)
    elif os.path.isdir(DEPS_PWSH_DIR):
        shutil.rmtree(DEPS_PWSH_DIR, ignore_errors=True)

    return install_pwsh()


def resolve_pwsh_download() -> list[tuple[str, str, int]]:
    """按尝试顺序返回 PowerShell 候选下载 (url, 版本, 期望字节数)。

    镜像只同步最新版本目录，钉死版本号会随上游发版 404，所以按索引页里的实际文件名拼 URL。
    遍历全部镜像收集候选：某个镜像索引可解析但下载时 403/限流，仍可依次试下一个镜像；
    与首个镜像版本一致的候选沿用它的 Content-Length 核对（同一文件），
    最后追加钉住版本的代理链兜底（期望字节数 0 表示不校验）。
    """
    import urllib.request

    pattern = re.compile(r"PowerShell-(\d+\.\d+\.\d+)-win-x64\.zip")
    candidates: list[tuple[str, str, int]] = []
    primary_version = ""
    primary_size = 0
    for index_url in PWSH_MIRROR_INDEX:
        try:
            with urllib.request.urlopen(index_url, timeout=30) as resp:
                page = resp.read().decode("utf-8", "replace")
        except Exception as e:
            print(f"[setup] Mirror index unavailable: {index_url}: {e}")
            continue
        m = pattern.search(page)
        if not m:
            continue
        version = m.group(1)
        if packages.version_tuple(version) < packages.version_tuple(PWSH_VERSION):
            continue  # 镜像停在旧版：装上也会被 ensure_pwsh 判为过期反复重装
        url = index_url + m.group(0)
        if not candidates:
            primary_version = version
            try:
                request = urllib.request.Request(url, method="HEAD")
                with urllib.request.urlopen(request, timeout=30) as resp:
                    primary_size = int(resp.headers.get("Content-Length") or 0)
            except Exception:
                primary_size = 0
        size = primary_size if version == primary_version else 0
        candidates.append((url, version, size))
    candidates.extend((url, PWSH_VERSION, 0) for url in PWSH_FALLBACK_URLS)
    return candidates


def _zip_ok(path: str) -> bool:
    """校验压缩包可打开且内容完整（截断下载在解压阶段才会暴露）。"""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            return zf.testzip() is None
    except Exception:
        return False


def install_pwsh() -> bool:
    """下载并解压 Portable PowerShell 7 到 data/deps/pwsh（镜像索引优先，代理链兜底）。"""
    candidates = resolve_pwsh_download()
    print("[setup] Downloading portable PowerShell...")
    os.makedirs(DEPS_PWSH_DIR, exist_ok=True)
    zip_path = os.path.join(paths.DEPS_DIR, "pwsh.zip")

    downloaded = ""
    for url, version, expected_size in candidates:
        try:
            if os.path.exists(zip_path):
                os.remove(zip_path)
            if not deps_python.download_file(url, zip_path, timeout=600):
                continue
            size = os.path.getsize(zip_path)
            # 版本随镜像漂移，字节数不固定；给了期望值就精确核对，否则至少 1MB 拒收错误页
            if expected_size:
                size_ok = (size == expected_size)
            else:
                size_ok = (size >= 1024 * 1024)
            if size_ok and _zip_ok(zip_path):
                downloaded = version
                break
            if not size_ok:
                print(f"[setup] Download size mismatch ({size} bytes): {url}")
            else:
                print(f"[setup] Downloaded archive is corrupt: {url}")
        except Exception as e:
            print(f"[setup] Download error: {e}")
        if os.path.exists(zip_path):
            try:
                os.remove(zip_path)
            except OSError:
                pass

    if not downloaded:
        print("[setup] Warning: portable PowerShell 7 download failed; using system PowerShell.")
        shutil.rmtree(DEPS_PWSH_DIR, ignore_errors=True)
        return False

    print("[setup] Extracting PowerShell...")
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(DEPS_PWSH_DIR)
    except Exception as e:
        print(f"[setup] Error: PowerShell extraction failed: {e}")
        shutil.rmtree(DEPS_PWSH_DIR, ignore_errors=True)
        return False
    finally:
        if os.path.exists(zip_path):
            os.remove(zip_path)

    with open(os.path.join(DEPS_PWSH_DIR, "VERSION"), "w", encoding="ascii") as f:
        f.write(downloaded)

    if not os.path.isfile(DEPS_PWSH):
        print("[setup] Error: PowerShell installation failed: pwsh.exe not found")
        return False

    try:
        check = subprocess.run(
            [DEPS_PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "exit 0"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as e:
        print(f"[setup] Warning: portable PowerShell check failed: {e}")
        return False
    if check.returncode != 0:
        print(f"[setup] Warning: portable PowerShell failed to start: {check.stderr.strip()[:200]}")
        return False

    print(f"[setup] Portable PowerShell {downloaded} installed.")
    return True
