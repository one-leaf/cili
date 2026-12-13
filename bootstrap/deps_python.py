"""托管 Python：检测/下载/解压 embeddable Python、配置 _pth、安装 pip、CJK 字体。"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
import zipfile

from bootstrap import paths

# 固定版本依赖包的字节数：下载后核对，拒收镜像返回的门户/错误 HTML 页或串包
PYTHON_EMBED_VERSION = "3.11.9"
PYTHON_EMBED_SIZE = 11_249_023
# 华为云偶发 403（WAF），阿里云 python-release 是同一个 embed 包（sha256 一致）
PYTHON_EMBED_URLS = [
    f"https://mirrors.huaweicloud.com/python/{PYTHON_EMBED_VERSION}/python-{PYTHON_EMBED_VERSION}-embed-amd64.zip",
    f"https://mirrors.aliyun.com/python-release/windows/python-{PYTHON_EMBED_VERSION}-embed-amd64.zip",
]


def check_deps_python_healthy() -> bool:
    """Check if existing deps Python is functional (pip works)."""
    python_exe = paths.get_deps_python()
    if not os.path.exists(python_exe):
        return False
    pip_exe = os.path.join(paths.DEPS_PYTHON_SCRIPTS, "pip.exe")
    if not os.path.exists(pip_exe):
        return False
    try:
        result = subprocess.run(
            [pip_exe, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result.returncode == 0
    except Exception:
        return False


def ensure_deps_python() -> bool:
    """Ensure deps Python exists and is functional."""
    if os.path.exists(paths.DEPS_PYTHON_DIR):
        if check_deps_python_healthy():
            print(f"[setup] Using existing deps Python: {paths.DEPS_PYTHON_DIR}")
            return True
        # Broken installation, recreate
        print(f"[setup] Deps Python is broken, recreating: {paths.DEPS_PYTHON_DIR}")
        shutil.rmtree(paths.DEPS_PYTHON_DIR, ignore_errors=True)

    return install_deps_python()


def download_file(url: str, dest: str, timeout: int = 300) -> bool:
    """下载文件到 dest，成功返回 True。

    优先用 stdlib urllib 直下：不依赖第三方包，也不像 certutil 那样容易被
    安全软件当作 LOLBIN 行为拦截。urllib 走 Python 自己的证书链与代理环境变量；
    失败（如企业代理换发证书）时回退 certutil（WinHTTP，走系统证书与代理）。
    """
    import urllib.request

    partial = dest + ".part"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            with open(partial, "wb") as f:
                shutil.copyfileobj(resp, f, 1024 * 256)
        if os.path.getsize(partial) > 0:
            os.replace(partial, dest)
            return True
        print(f"[setup] Download failed (empty file): {url}")
    except Exception as e:
        print(f"[setup] Download error (urllib): {url}: {e}")
    finally:
        if os.path.exists(partial):
            try:
                os.remove(partial)
            except OSError:
                pass

    try:
        result = subprocess.run(
            ["certutil", "-urlcache", "-split", "-f", url, dest],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if (result.returncode == 0 and os.path.exists(dest)
                and os.path.getsize(dest) > 0):
            return True
        print(f"[setup] Download failed (certutil): {url}: {result.stderr.strip()[:200]}")
    except Exception as e:
        print(f"[setup] Download error (certutil): {url}: {e}")

    if os.path.exists(dest):
        try:
            os.remove(dest)
        except OSError:
            pass
    return False


def install_deps_python() -> bool:
    """Download and configure embeddable Python to data/deps/python."""
    # Embeddable Python has python.exe at root
    embed_python = os.path.join(paths.DEPS_PYTHON_DIR, "python.exe")

    print("[setup] Downloading embeddable Python 3.11.9...")

    # Clean up existing directory
    if os.path.exists(paths.DEPS_PYTHON_DIR):
        shutil.rmtree(paths.DEPS_PYTHON_DIR, ignore_errors=True)
    os.makedirs(paths.DEPS_PYTHON_DIR, exist_ok=True)

    # Download embeddable Python（多镜像，华为云偶发 403 时换阿里云）
    zip_path = os.path.join(paths.DEPS_DIR, "python-embed.zip")
    downloaded = False
    try:
        for url in PYTHON_EMBED_URLS:
            if download_file(url, zip_path, timeout=300):
                if os.path.getsize(zip_path) == PYTHON_EMBED_SIZE:
                    downloaded = True
                    break
                print(f"[setup] Error: embeddable Python zip size mismatch: {url}")
            if os.path.exists(zip_path):
                os.remove(zip_path)
    except Exception as e:
        print(f"[setup] Error: download failed: {e}")
    if not downloaded:
        print("[setup] Error: download failed")
        return False

    # Extract
    print("[setup] Extracting Python...")
    try:
        with zipfile.ZipFile(zip_path, 'r') as zf:
            zf.extractall(paths.DEPS_PYTHON_DIR)
    except Exception as e:
        print(f"[setup] Error: extraction failed: {e}")
        return False
    finally:
        if os.path.exists(zip_path):
            os.remove(zip_path)

    # Configure _pth file
    pth_files = [f for f in os.listdir(paths.DEPS_PYTHON_DIR) if f.endswith("._pth")]
    if not pth_files:
        print("[setup] Error: _pth file not found")
        return False

    pth_path = os.path.join(paths.DEPS_PYTHON_DIR, pth_files[0])
    print(f"[setup] Configuring _pth file: {pth_path}")

    try:
        with open(pth_path, 'r', encoding='utf-8') as f:
            lines = f.readlines()

        new_lines = []
        has_lib_site = False
        for line in lines:
            line = line.strip()
            if line == '#import site':
                new_lines.append('import site\n')
            elif line == 'Lib\\site-packages':
                new_lines.append(line + '\n')
                has_lib_site = True
            else:
                new_lines.append(line + '\n')

        if not has_lib_site:
            new_lines.append('Lib\\site-packages\n')

        # Add project root for imports
        new_lines.append(paths.PROJECT_ROOT + '\n')

        with open(pth_path, 'w', encoding='utf-8') as f:
            f.writelines(new_lines)
    except Exception as e:
        print(f"[setup] Error: _pth configuration failed: {e}")
        return False

    # Install pip
    print("[setup] Installing pip...")
    get_pip_path = os.path.join(paths.DEPS_PYTHON_DIR, "get-pip.py")
    try:
        # 使用阿里云镜像下载 get-pip.py
        if not download_file("https://mirrors.aliyun.com/pypi/get-pip.py",
                              get_pip_path, timeout=120):
            print("[setup] Error: pip download failed")
            return False

        # 使用华为云源安装 pip
        result = subprocess.run(
            [embed_python, get_pip_path, "-i", "https://repo.huaweicloud.com/repository/pypi/simple/", "--no-warn-script-location"],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0:
            print(f"[setup] Error: pip installation failed: {result.stderr.strip()[:200]}")
            return False
    except Exception as e:
        print(f"[setup] Error: pip installation failed: {e}")
        return False
    finally:
        if os.path.exists(get_pip_path):
            os.remove(get_pip_path)

    print("[setup] Embeddable Python configured successfully.")
    return True


def init_mplfonts() -> None:
    """Initialize matplotlib CJK font support.

    Steps:
    1. Write rc file (HarmonyOS Sans SC if available, otherwise Microsoft YaHei)
    2. Bundle HarmonyOS Sans SC fonts into matplotlib's font dir (子进程可见)
    3. Clear font cache so matplotlib picks up new fonts
    """
    try:
        import matplotlib
    except ImportError as e:
        # 字体初始化是可选能力：matplotlib 或其传递依赖缺失时不应阻塞服务启动
        print(f"[setup] Warning: matplotlib unavailable ({e}); skipping CJK font init")
        return
    mpl_config_dir = os.path.join(paths.DEPS_PYTHON_DIR, "matplotlib")
    rc_file = os.path.join(mpl_config_dir, "matplotlibrc")

    # 检查鸿蒙黑体 SC 是否可用（start.ps1 解压到 data/deps/fonts/HarmonyOS Sans/HarmonyOS_Sans_SC/）
    fonts_dir = os.path.join(paths.DEPS_DIR, "fonts")
    harmony_sc_dir = os.path.join(fonts_dir, "HarmonyOS Sans", "HarmonyOS_Sans_SC")
    use_harmony = os.path.isdir(harmony_sc_dir) and any(
        f.endswith(".ttf") for f in os.listdir(harmony_sc_dir)
    )

    # 检查 rc 文件是否完整
    rc_complete = False
    if os.path.exists(rc_file):
        try:
            with open(rc_file, "r", encoding="utf-8") as f:
                content = f.read()
            if use_harmony and "HarmonyOS Sans SC" in content and "font.monospace" in content:
                rc_complete = True
            elif not use_harmony and "Microsoft YaHei" in content and "HarmonyOS" not in content:
                rc_complete = True
        except Exception:
            pass

    # Step 1: Write rc file if needed
    if not rc_complete:
        try:
            os.makedirs(mpl_config_dir, exist_ok=True)
            if use_harmony:
                content = (
                    "# Cili Agent - CJK font config (HarmonyOS Sans SC first)\n"
                    "font.family: sans-serif\n"
                    "font.sans-serif: HarmonyOS Sans SC, Microsoft YaHei, SimHei, SimSun, Segoe UI Symbol, sans-serif\n"
                    "font.monospace: Consolas, Cascadia Mono, Courier New, NSimSun, Microsoft YaHei, DejaVu Sans Mono, monospace\n"
                    "axes.unicode_minus: False\n"
                )
            else:
                content = (
                    "# Cili Agent - CJK font config (Microsoft YaHei first)\n"
                    "font.family: sans-serif\n"
                    "font.sans-serif: Microsoft YaHei, SimHei, SimSun, Segoe UI Symbol, sans-serif\n"
                    "font.monospace: Consolas, Cascadia Mono, Courier New, NSimSun, Microsoft YaHei, DejaVu Sans Mono, monospace\n"
                    "axes.unicode_minus: False\n"
                )
            with open(rc_file, "w", encoding="utf-8") as f:
                f.write(content)
            print(f"[setup] matplotlibrc written (HarmonyOS Sans SC: {use_harmony})")
        except Exception as e:
            print(f"[setup] Failed to write matplotlibrc: {e}")
            return

    # Step 2: 把鸿蒙 SC 字体复制到 matplotlib 内置字体目录（子进程可发现）
    if use_harmony:
        try:
            mpl_ttf_dir = os.path.join(
                os.path.dirname(matplotlib.__file__), "mpl-data", "fonts", "ttf")
            if os.path.isdir(mpl_ttf_dir):
                copied = 0
                for fname in os.listdir(harmony_sc_dir):
                    if fname.endswith(".ttf"):
                        src = os.path.join(harmony_sc_dir, fname)
                        dst = os.path.join(mpl_ttf_dir, fname)
                        if (not os.path.exists(dst)
                                or os.path.getsize(dst) != os.path.getsize(src)):
                            shutil.copy2(src, dst)
                            copied += 1
                if copied:
                    print(f"[setup] HarmonyOS Sans SC fonts copied ({copied} files)")
                else:
                    print("[setup] HarmonyOS Sans SC fonts already bundled")
        except Exception as e:
            print(f"[setup] Failed to bundle HarmonyOS Sans SC fonts: {e}")

    # Step 3: Clear font cache so matplotlib picks up new/updated fonts on next use
    for cache_file in glob.glob(os.path.join(mpl_config_dir, "fontlist-*.json")):
        try:
            os.remove(cache_file)
            print("[setup] Cleared stale font cache")
        except Exception:
            pass

    print("[setup] matplotlib CJK fonts initialized successfully")
