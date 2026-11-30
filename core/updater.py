"""自动升级模块：新版本代码包 zip 的下载与应用，三段式分工。

- 下载（download_upgrade_zip，由启动后台线程与 Web UI 升级按钮触发；
  scripts/upgrade.ps1 手动下载也落到同一位置）：检查 GitHub 远端版本，
  有更新则把代码包 zip 下载到脚本目录（项目根，cili-update.zip），不动本地代码。
  后台线程按「启动后半小时首次检查、之后每 24 小时一次」静默定时检查，
  用户不需要手动触发。
- 应用（apply_pending_upgrade，两条路径都收敛到它）：
  a) start.ps1 启动循环：每次拉起服务前先跑 ``main.py --apply-upgrade-only``
     在独立短进程中应用升级包（应用后即退出），服务进程从磁盘全新代码启动，
     不存在新旧代码混跑；
  b) main.py 服务进程内兜底（直接 python main.py 启动等场景）：启动早期检测
     到升级包，包版本不低于本地才解压覆盖（版本一致也应用，用于修复本地文件
     损坏；备份 + 残余清理 + 失败回滚）。应用成功且由 start.ps1 托管时以退出
     码 ``core.restart.RESTART_EXIT_CODE`` 退出，交回启动循环以全新进程重新加载代码。
- 运行中重启：协议与空闲调度见 ``core/restart.py``（本模块只负责升级包下载与应用）。
- 应用成功后在全局收件箱写一条通知（同一版本只写一次）；已打开的网页由前端
  version.json 探测到版本变化后自动刷新。

重启协议只在 start.ps1 托管下生效（启动前设 CILI_LAUNCHER=ps1，重启迭代前设
CILI_LAUNCH_RESTART=1 抑制浏览器自动打开）。直接 python main.py 启动时无循环
接管，进程退出后无人拉起，因此自动重启与手动重启端点均拒绝执行，保持旧行为：
提示「重启服务后自动应用」。

覆盖逻辑只在 apply_zip 一处实现（下载方不直接改代码，统一收敛到启动时应用）。

版本比对来源是 web/static/version.json 的 version 字段（格式 vYYYYMMDD），
由 .githooks pre-commit hook 每次提交时自动更新为当天日期：
- 本地 version.json 缺失或不可读时按 0.0.0 处理
- 远端 version.json 拉取失败视为"检查失败"，跳过升级（不影响服务启动）

用法:
    from core.updater import start_auto_upgrade
    start_auto_upgrade()      # 后台线程：启动后半小时首次检查，之后每天检查一次
    apply_pending_upgrade()   # 启动早期调用：应用脚本目录下已下载的升级包
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import zipfile
from pathlib import Path

from core import restart
from core.config import PROJECT_ROOT
from core.upgrade_archive import (  # noqa: F401 —— 测试按 updater._copy_tree 打补丁
    _copy_tree,
    _files_equal,
    _prune_dir,
    _prune_stale_files,
)

logger = logging.getLogger(__name__)

# 本地版本文件（version 字段，与 GitHub 仓库 web/static/version.json 对应）
VERSION_FILE = PROJECT_ROOT / "web" / "static" / "version.json"

# 升级包文件名（下载到脚本目录，即项目根目录，启动时从这里检测）
UPGRADE_ZIP_NAME = "cili-update.zip"



# 代码包镜像 URL（与 scripts/upgrade.ps1 一致）：代理镜像优先，GitHub 直连兜底
MIRROR_URLS = {
    "ghproxy": "https://ghproxy.net/https://github.com/one-leaf/cili/archive/refs/heads/main.zip",
    "ghfast": "https://ghfast.top/https://github.com/one-leaf/cili/archive/refs/heads/main.zip",
    "gh-proxy": "https://gh-proxy.com/https://github.com/one-leaf/cili/archive/refs/heads/main.zip",
    "github": "https://github.com/one-leaf/cili/archive/refs/heads/main.zip",
}

# 版本文件 URL：代理镜像优先，raw 直连兜底
VERSION_URLS = [
    "https://ghproxy.net/https://raw.githubusercontent.com/one-leaf/cili/main/web/static/version.json",
    "https://ghfast.top/https://raw.githubusercontent.com/one-leaf/cili/main/web/static/version.json",
    "https://gh-proxy.com/https://raw.githubusercontent.com/one-leaf/cili/main/web/static/version.json",
    "https://raw.githubusercontent.com/one-leaf/cili/main/web/static/version.json",
]

# 升级时排除的顶层目录（用户数据与版本控制目录不覆盖）
_EXCLUDE_DIRS = {"data", "workspace", "workspaces", ".git"}


def _current_exclude_dirs() -> set[str]:
    """当前升级排除名单：静态名单 + 配置的工作区根（仅当它是项目根的直接子目录）。"""
    dirs = set(_EXCLUDE_DIRS)
    try:
        from core.config import PROJECT_ROOT, load_workspaces_index, workspaces_root

        project = Path(PROJECT_ROOT).resolve()
        root = Path(workspaces_root())
        if root.parent.resolve() == project:
            dirs.add(root.name)
        # 单个工作区也可能落在项目根下的自定义顶层目录
        for entry in load_workspaces_index():
            directory = str(entry.get("directory") or "")
            if not directory:
                continue
            path = Path(directory)
            if path.parent.resolve() == project:
                dirs.add(path.name)
    except Exception:  # noqa: BLE001 —— 排除名单计算失败不应阻断升级
        pass
    return dirs

# GitHub 仓库归档解压出的根目录前缀（{repo}-{branch}，one-leaf/cili@main → cili-main）
_ARCHIVE_ROOT_PREFIX = "cili-main"

# 应用升级锁：启动应用升级时互斥，防止并发覆盖运行代码
_upgrade_lock = threading.Lock()

# 下载锁 + 进行中标记：后台自动下载与 Web UI 手动下载互斥（W7）
_download_lock = threading.Lock()
_download_in_progress = False

# 下载进度（字节）：_download_zip 在下载线程内更新，状态接口读取供 UI 显示百分比。
# 按「当前镜像的本次尝试」计数，镜像失败重试时从 0 重新开始；
# 响应无 Content-Length（分块传输）时 total 为 None，前端只显示已下载量。
_downloaded_bytes = 0
_download_total_bytes: int | None = None


def get_download_progress() -> dict:
    """当前下载进度：{"downloaded": int, "total": int | None}。"""
    return {"downloaded": _downloaded_bytes, "total": _download_total_bytes}


def _reset_download_progress() -> None:
    global _downloaded_bytes, _download_total_bytes
    _downloaded_bytes = 0
    _download_total_bytes = None


def get_upgrade_zip_path() -> Path:
    """升级包存放路径（脚本目录，即项目根目录）。"""
    return PROJECT_ROOT / UPGRADE_ZIP_NAME


def _post_download_hint() -> str:
    """下载完成后的提示语（是否自动重启取决于启动方式）。"""
    return "将在空闲时自动重启应用" if restart.is_launcher_managed() else "重启服务后自动应用"


def get_local_version() -> str:
    """读取本地版本号（version.json 的 version 字段）；缺失或不可读时返回 0.0.0。"""
    try:
        data = json.loads(VERSION_FILE.read_text(encoding="utf-8"))
        return str(data.get("version", "")).strip() or "0.0.0"
    except Exception:
        return "0.0.0"


def parse_version(version: str) -> tuple[int, ...]:
    """解析版本号（如 '1.2.3'）为可比较的整数元组；非数字段按 0 处理。"""
    parts = []
    for seg in str(version).strip().split("."):
        digits = "".join(ch for ch in seg if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def is_newer_version(remote: str, local: str) -> bool:
    """remote > local 返回 True（长度不足的段按 0 对齐比较）。"""
    rv, lv = parse_version(remote), parse_version(local)
    n = max(len(rv), len(lv))
    return rv + (0,) * (n - len(rv)) > lv + (0,) * (n - len(lv))


def _download_text(urls: list[str], timeout: float = 30) -> str | None:
    """依次尝试 URL 下载文本内容（版本文件），全部失败返回 None。"""
    try:
        import httpx

        with httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": "Cili-Agent-Updater"},
        ) as client:
            for url in urls:
                try:
                    resp = client.get(url)
                    if resp.status_code == 200 and resp.text.strip():
                        return resp.text.strip()
                except Exception as e:
                    logger.warning(f"[updater] 下载失败: {url}: {e}")
    except Exception as e:
        logger.warning(f"[updater] 网络请求失败: {e}")
    return None


def fetch_remote_version() -> str | None:
    """获取 GitHub 仓库 version.json 的 version 字段。"""
    text = _download_text(VERSION_URLS)
    if not text:
        return None
    try:
        data = json.loads(text)
        return str(data.get("version", "")).strip() or None
    except Exception as e:
        logger.warning(f"[updater] 解析远端版本失败: {e}")
        return None


def check_update() -> tuple[bool, str, str | None]:
    """检查 GitHub 是否有新版本。

    Returns:
        (has_update, local_version, remote_version)；remote_version 为 None 表示检查失败。
    """
    local = get_local_version()
    remote = fetch_remote_version()
    if remote is None:
        return False, local, None
    return is_newer_version(remote, local), local, remote


def read_zip_version(zip_path: str) -> str | None:
    """读取升级包内 web/static/version.json 的 version 字段；缺失或损坏返回 None。"""
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                name = info.filename.replace("\\", "/")
                # 兼容带仓库根目录（cili-main/...）与无根目录两种包结构
                if name == "web/static/version.json" or name.endswith("/web/static/version.json"):
                    data = json.loads(zf.read(info).decode("utf-8"))
                    return str(data.get("version", "")).strip() or None
    except Exception as e:
        logger.warning(f"[updater] 读取升级包版本失败: {e}")
    return None


def is_downloading() -> bool:
    """是否有升级包下载任务进行中。"""
    return _download_in_progress


# 最近一次升级包下载的结果（自动 worker 与 Web UI 手动下载**共用同一份**，
# UI 轮询 /api/update/status 读取）。busy 拒绝不写这里——否则会覆盖真正持有
# 下载的线程的最终结果（并发 POST 时第二个线程抢锁失败就会发生）。
_last_download_result: dict | None = None


def get_last_download_result() -> dict | None:
    """最近一次升级包下载的结果（自动/手动共用）；尚未下载过为 None。"""
    return _last_download_result


def reset_last_download_result() -> None:
    """清空结果（新的手动下载开始时调用，让 UI 区分「本次」与「上次」）。"""
    global _last_download_result
    _last_download_result = None


def download_upgrade_zip(remote_version: str | None = None) -> dict:
    """下载新版本代码包到脚本目录（只下载不应用，重启后由 apply_pending_upgrade 应用）。

    已有相同版本的升级包时跳过重复下载；下载先落临时文件，校验通过后原子替换，
    避免半成品包被误认为有效升级包。

    无论自动 worker 还是 Web 手动下载调用，**结果都记录在模块级**
    ``_last_download_result``——UI 轮询状态接口时据此判断结束并展示成败。
    busy 拒绝不记录（它不属于本次下载）。

    Args:
        remote_version: 已知的远端版本号；缺省时现场检查 GitHub。

    Returns:
        成功: {"success": True, "message": str, "skipped": bool}
        失败: {"success": False, "error": str}
        忙:   {"success": False, "error": str, "busy": True}
    """
    global _download_in_progress, _last_download_result
    if not _download_lock.acquire(blocking=False):
        return {"success": False, "error": "已有下载任务进行中", "busy": True}
    _download_in_progress = True
    _reset_download_progress()
    result: dict = {"success": False, "error": "下载流程异常中断"}
    try:
        result = _do_download(remote_version)
    except Exception as e:  # noqa: BLE001 —— 任何异常都要变成可展示的结果
        logger.exception("[updater] 下载升级包异常")
        result = {"success": False, "error": str(e)}
    finally:
        # 结果与「下载中」在同一步收尾：轮询侧不会看到 downloading=False 而结果还是空的窗口
        _last_download_result = result
        _download_in_progress = False
        _reset_download_progress()
        _download_lock.release()
    return result


def _do_download(remote_version: str | None) -> dict:
    """实际下载流程（调用方持有下载锁并负责记录结果）。"""
    if remote_version is None:
        remote_version = fetch_remote_version()
    if not remote_version:
        return {"success": False, "error": "版本检查失败（网络异常）"}

    zip_path = get_upgrade_zip_path()
    if zip_path.exists():
        existing = read_zip_version(str(zip_path))
        if existing == remote_version:
            return {"success": True, "skipped": True,
                    "message": f"升级包 {remote_version} 已下载，{_post_download_hint()}"}

    tmp_path = zip_path.parent / (zip_path.name + ".downloading")
    try:
        downloaded, last_error = _download_zip(list(MIRROR_URLS.values()), str(tmp_path))
        if not downloaded:
            return {"success": False, "error": f"所有镜像均下载失败：{last_error}"}
        # 落盘前校验：包损坏或缺版本信息直接判失败，不占用升级包路径
        if read_zip_version(str(tmp_path)) is None:
            return {"success": False, "error": "下载的升级包无效（缺少版本信息或已损坏）"}
        os.replace(str(tmp_path), str(zip_path))
    finally:
        tmp_path.unlink(missing_ok=True)

    return {"success": True, "skipped": False,
            "message": f"升级包 {remote_version} 已下载，{_post_download_hint()}"}


def _download_zip(urls: list[str], dest: str, timeout: float = 120) -> tuple[bool, str]:
    """依次尝试镜像下载代码包 zip 到 dest。返回 (是否成功, 最后错误信息)。

    下载过程中持续更新模块级进度（get_download_progress 读取），供 UI 显示百分比。
    """
    global _downloaded_bytes, _download_total_bytes
    last_error = ""
    try:
        import httpx

        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            for url in urls:
                # 每次镜像尝试都从 0 开始计数：失败重试期间不显示上一个镜像的冻结进度
                _downloaded_bytes = 0
                _download_total_bytes = None
                try:
                    wrote = False
                    with client.stream("GET", url) as resp:
                        resp.raise_for_status()
                        # 有 Content-Encoding 时 Content-Length 是编码后大小，
                        # 而 iter_bytes 给出解码后字节，用它算百分比会超过 100%
                        encoding = (resp.headers.get("content-encoding") or "").strip().lower()
                        if encoding in ("", "identity"):
                            try:
                                _download_total_bytes = int(resp.headers.get("content-length") or 0) or None
                            except (TypeError, ValueError):
                                _download_total_bytes = None
                        with open(dest, "wb") as f:
                            for chunk in resp.iter_bytes():
                                if chunk:
                                    f.write(chunk)
                                    wrote = True
                                    _downloaded_bytes += len(chunk)
                    if not wrote:
                        raise ValueError("empty response body")
                    return True, ""
                except Exception as e:
                    last_error = str(e)
                    logger.warning(f"[updater] 下载失败: {url}: {e}")
    except Exception as e:
        return False, str(e)
    return False, last_error or "所有镜像均下载失败"


def _safe_extract(zip_path: str, dest_dir: str) -> str | None:
    """安全解压代码包：逐条目校验路径，拒绝绝对路径与 .. 穿越（zip-slip）。

    Returns:
        str | None: 解压出的仓库根目录（如 cili-main/），失败返回 None
    """
    try:
        os.makedirs(dest_dir, exist_ok=True)
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                name = info.filename.replace("\\", "/")
                if name.startswith("/") or ".." in Path(name).parts:
                    logger.error(f"[updater] 压缩包包含非法路径条目: {info.filename}")
                    return None
            zf.extractall(dest_dir)
    except Exception as e:
        logger.error(f"[updater] 解压失败: {e}")
        return None

    for name in os.listdir(dest_dir):
        if name.startswith(_ARCHIVE_ROOT_PREFIX):
            return os.path.join(dest_dir, name)
    logger.error(f"[updater] 解压后未找到 {_ARCHIVE_ROOT_PREFIX} 目录")
    return None


def _restore_tree(backup: str, dst: str, exclude_dirs: set[str]) -> str | None:
    """回滚：用备份恢复被覆盖文件，再删除升级新增的文件/目录。

    Returns:
        str | None: None 表示成功，否则返回错误信息。
    """
    try:
        _copy_tree(backup, dst, exclude_dirs)
        # 删除升级引入、备份中不存在的文件与空目录，使代码树回到升级前状态
        for root, dirs, files in os.walk(dst):
            dirs[:] = [d for d in dirs if d not in exclude_dirs]
            for f in files:
                abs_path = os.path.join(root, f)
                rel = os.path.relpath(abs_path, dst)
                if not os.path.exists(os.path.join(backup, rel)):
                    os.remove(abs_path)
        for root, dirs, files in os.walk(dst, topdown=False):
            dirs[:] = [d for d in dirs if d not in exclude_dirs]
            rel = os.path.relpath(root, dst)
            if rel == "." or os.path.exists(os.path.join(backup, rel)):
                continue
            try:
                os.rmdir(root)
            except OSError:
                pass  # 非空目录（还有备份中也存在的子文件）忽略
        return None
    except Exception as e:
        logger.error(f"[updater] 回滚失败: {e}")
        return str(e)


def _cleanup_memory_git_dirs() -> int:
    """清理残留 memory/.git（实现见 core.memory_store.cleanup_all_memory_git）。"""
    from core.memory_store import cleanup_all_memory_git

    return cleanup_all_memory_git()

def apply_zip(zip_path: str) -> dict:
    """将升级包 zip 解压覆盖到项目目录（不含下载）。

    覆盖前先备份当前代码；覆盖后删除新版本已移除的残余文件/目录
    （_prune_stale_files），避免旧版文件残留。任一阶段失败自动回滚，
    避免代码树不一致导致无法启动。

    Returns:
        成功: {"success": True, "message": str,
               "changes": {"updated": [...], "added": [...], "deleted": [...]}}
               changes 为实际写入/删除文件的相对路径清单（内容未变的文件不列入）
        失败: {"success": False, "error": str}
    """
    if not _upgrade_lock.acquire(blocking=False):
        return {"success": False, "error": "已有升级任务进行中，请稍后重试"}

    old_version = get_local_version()
    changes = {"updated": [], "added": [], "deleted": []}
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_extract = os.path.join(temp_dir, "extract")
            backup_dir = os.path.join(temp_dir, "backup")

            extracted_dir = _safe_extract(zip_path, temp_extract)
            if not extracted_dir:
                return {"success": False, "error": "解压失败或解压目录未找到"}

            # 覆盖前备份当前代码（data/workspace/.git 不受升级影响，无需备份）
            exclude_dirs = _current_exclude_dirs()
            try:
                os.makedirs(backup_dir, exist_ok=True)
                _copy_tree(str(PROJECT_ROOT), backup_dir, exclude_dirs)
            except Exception as e:
                return {"success": False, "error": f"备份当前代码失败：{str(e)}"}

            try:
                _copy_tree(extracted_dir, str(PROJECT_ROOT), exclude_dirs, changes)
                _prune_stale_files(str(PROJECT_ROOT), extracted_dir, exclude_dirs,
                                   changes["deleted"])
            except Exception as e:
                rollback_error = _restore_tree(backup_dir, str(PROJECT_ROOT), exclude_dirs)
                if rollback_error:
                    return {"success": False, "error": f"更新文件失败：{e}；回滚也失败：{rollback_error}"}
                return {"success": False, "error": f"更新文件失败，已回滚到升级前版本：{str(e)}"}
    finally:
        _upgrade_lock.release()

        # 升级后清理历史遗留的 memory/.git 目录（旧版本曾为每个工作区建立独立 git 仓库）
        cleaned = _cleanup_memory_git_dirs()
        if cleaned:
            logger.info(f"[updater] 已清理 {cleaned} 个残留 memory git 目录")

    for files in changes.values():
        files.sort()
    # __pycache__/.pyc 属运行产物回收而非版本变更，每次升级都会成批删除，不进报告
    changes["deleted"] = [p for p in changes["deleted"]
                          if "__pycache__" not in p and not p.endswith((".pyc", ".pyo"))]

    new_version = get_local_version()
    version_part = (f"{old_version} → {new_version}"
                    if new_version != old_version else f"{new_version}，版本一致")
    parts = []
    if changes["updated"]:
        parts.append(f"更新 {len(changes['updated'])} 个")
    if changes["added"]:
        parts.append(f"新增 {len(changes['added'])} 个")
    if changes["deleted"]:
        parts.append(f"删除 {len(changes['deleted'])} 个")
    detail = "，".join(parts) if parts else "无文件变更"
    return {"success": True, "message": f"升级完成（{version_part}）：{detail}",
            "changes": changes}


def _safe_unlink(path: Path) -> bool:
    """尽力删除文件，失败仅记录日志（如被杀毒软件短暂占用）。返回是否删除成功。"""
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError as e:
        logger.warning(f"[updater] 删除 {path.name} 失败: {e}")
        return False


def _log_changes(changes: dict | None) -> None:
    """逐条列出升级变更的文件（启动日志中可见哪些文件被更新/新增/删除）。"""
    if not changes:
        return
    for label, key in (("更新", "updated"), ("新增", "added"), ("删除", "deleted")):
        for rel in changes.get(key, ()):
            logger.info(f"[updater] {label}: {rel}")


# 应用失败标记与「失败时不自动重启」的保护在 core/restart.py
# （apply_pending_upgrade 通过 restart.note_apply_failed 上报）。


def _notify_upgrade_applied(version: str, message: str, will_restart: bool) -> None:
    """升级应用成功后在全局收件箱写一条通知（同一版本只提醒一次）。

    通知失败（如收件箱文件被占用）只记日志，不阻断升级与重启流程。
    """
    try:
        from core.inbox import get_inbox_store

        body = f"{message}。"
        body += ("服务将自动重启，已打开的网页会自动刷新。"
                 if will_restart else "重启服务后生效。")
        get_inbox_store().add(
            title=f"系统已升级到 {version}",
            body=body,
            level="success",
            source_type="system",
            dedupe_key=f"upgrade-applied:{version}",
        )
    except Exception as e:  # noqa: BLE001 —— 通知失败不能阻断升级流程
        logger.warning(f"[updater] 写入升级通知失败: {e}")


def apply_pending_upgrade() -> dict | None:
    """启动时应用脚本目录下的升级包（main.py 启动早期调用）。

    检查脚本目录下是否存在升级包，存在时：
    - 包内版本不低于本地 → 解压覆盖（apply_zip；版本一致也应用，用于修复
      本地文件损坏），成功后删除升级包，继续启动并逐条列出变更文件
    - 本地版本高于包内（防降级）/ 包无效 → 删除升级包，按原版本启动
    - 应用失败 → 保留升级包，下次启动重试

    Returns:
        None 表示无升级包；否则返回处理结果 dict（success/message/error，
        应用成功且升级包删除成功时额外带 restart=True——调用方据此决定是否
        交回启动循环以全新进程加载新代码）。
    """
    zip_path = get_upgrade_zip_path()
    # 清理上次下载中断残留的临时文件（正常由 download_upgrade_zip 的 finally 清理）
    _safe_unlink(zip_path.parent / (zip_path.name + ".downloading"))
    if not zip_path.exists():
        return None

    local = get_local_version()
    zip_version = read_zip_version(str(zip_path))
    if zip_version is None:
        logger.warning("[updater] 升级包无效（缺少版本信息或已损坏），删除后按原版本启动")
        _safe_unlink(zip_path)
        return {"success": False, "error": "升级包无效，已删除"}

    if is_newer_version(local, zip_version):
        logger.info(f"[updater] 本地版本 {local} 高于升级包 {zip_version}，跳过（防降级），删除升级包")
        _safe_unlink(zip_path)
        return {"success": True, "message": f"本地版本 {local} 高于升级包 {zip_version}，已跳过"}

    logger.info(f"[updater] 发现待应用升级包 {zip_version}（当前 {local}），开始解压覆盖...")
    result = apply_zip(str(zip_path))
    # 记录本次启动是否出现过应用失败：失败时升级包保留、版本不变，自动升级
    # 线程下次仍会看到「有新版本 + 包已下载」，若继续安排空闲重启会形成
    # 「重启 → 应用失败 → 再重启」的循环（启动循环上限耗尽后服务会停掉）
    restart.note_apply_failed(not result.get("success"))
    if result.get("success"):
        # 删除失败时不置 restart 标记：升级包残留会让下次启动重复应用，
        # 若配合启动循环的退出码协议会形成重启循环
        if _safe_unlink(zip_path):
            result["restart"] = True
            logger.info(f"[updater] {result.get('message')}，继续启动")
        else:
            logger.warning("[updater] 升级包删除失败，本次不请求重启（下次启动重试删除）")
        _log_changes(result.get("changes"))
        _notify_upgrade_applied(
            version=zip_version,
            message=str(result.get("message") or ""),
            will_restart=bool(result.get("restart")),
        )
    else:
        logger.warning(f"[updater] 应用升级包失败: {result.get('error')}（保留升级包，下次启动重试）")
    return result


# 自动升级节奏：启动后等待半小时再首次检查（避开启动高峰），之后每 24 小时检查一次
AUTO_UPGRADE_STARTUP_DELAY = 30 * 60
AUTO_UPGRADE_INTERVAL = 24 * 60 * 60

# 后台线程句柄与停止信号（停止信号供测试/关停使用，正常运行随进程退出）
_auto_upgrade_thread: threading.Thread | None = None
_auto_upgrade_stop = threading.Event()
_auto_upgrade_lock = threading.Lock()


def _run_auto_upgrade_check() -> None:
    """单次静默检查：有更新则下载升级包，下载完成后安排空闲重启应用。

    所有异常在此兜住——定时循环不能因一次网络故障或磁盘问题而停止。
    """
    try:
        has_update, local, remote = check_update()
        if remote is None:
            logger.warning("[updater] 版本检查失败（网络异常），跳过本次自动升级")
            return
        if not has_update:
            logger.info(f"[updater] 已是最新版本（{local}）")
            return
        logger.info(f"[updater] 发现新版本 {remote}（本地 {local}），下载升级包...")
        result = download_upgrade_zip(remote)
        if result.get("success"):
            logger.info(f"[updater] {result.get('message')}")
            # 下载完成后安排「等空闲自动重启」（仅 start.ps1 托管且未关闭时生效）
            if restart.schedule_idle_restart(f"自动下载的升级包 {remote} 已就绪"):
                logger.info("[updater] 已安排：等待会话空闲后自动重启应用升级包")
        else:
            logger.warning(f"[updater] 下载升级包失败: {result.get('error')}")
    except Exception as e:  # noqa: BLE001 —— 单次检查失败不终止定时循环
        logger.error(f"[updater] 自动升级检查异常: {e}")


def _auto_upgrade_worker(startup_delay: float, interval: float) -> None:
    """后台定时升级：启动延迟后首次检查，之后按 interval 秒循环检查。"""
    # 每次启动都清理一次残留的 memory git 目录（与版本无关，共享工作区准备）
    try:
        cleaned = _cleanup_memory_git_dirs()
        if cleaned:
            logger.info(f"[updater] 已清理 {cleaned} 个残留 memory git 目录")
    except Exception as e:  # noqa: BLE001 —— 清理失败不影响升级检查
        logger.warning(f"[updater] 清理 memory git 目录失败: {e}")

    if _auto_upgrade_stop.wait(startup_delay):
        return
    while True:
        _run_auto_upgrade_check()
        if _auto_upgrade_stop.wait(interval):
            return


def start_auto_upgrade(startup_delay: float = AUTO_UPGRADE_STARTUP_DELAY,
                       interval: float = AUTO_UPGRADE_INTERVAL) -> threading.Thread:
    """后台线程启动定时自动升级：启动后延迟 startup_delay 秒首次检查，之后每 interval 秒检查。

    只下载不应用——解压覆盖统一在下一次启动时由 apply_pending_upgrade 完成，
    下载后的版本切换由空闲重启（core.restart）在不影响运行中会话时完成。
    重复调用不会启动第二个线程，返回已在运行的线程。
    """
    global _auto_upgrade_thread
    with _auto_upgrade_lock:
        if _auto_upgrade_thread is not None and _auto_upgrade_thread.is_alive():
            return _auto_upgrade_thread
        _auto_upgrade_stop.clear()
        _auto_upgrade_thread = threading.Thread(
            target=_auto_upgrade_worker, args=(startup_delay, interval),
            daemon=True, name="AutoUpgrade",
        )
        _auto_upgrade_thread.start()
        return _auto_upgrade_thread
