"""工作区技能安装：地址解析、下载、ZIP 校验、候选枚举、staging、落位/删除。

技能直接放在 ``{workspace}/.cili/skills/{id}/``，没有索引文件：安装即生效、
删除即移除。安装来源只支持 GitHub 仓库/子目录链接和任意 HTTP(S) ZIP 链接；
下载先落 ``{workspace}/.cili/tmp/skills/{token}/``，校验通过后再 rename 落位。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat as stat_mod
import threading
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import httpx

from core import skills_catalog
from core.fs_utils import atomic_write_json, is_path_within
from core.interface_profile import registered_profile_names

# 下载与解压上限（技能是文本 + 少量脚本，超过这个量级通常不是技能包）
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024
MAX_SKILL_FILES = 1000
MAX_SKILL_BYTES = 50 * 1024 * 1024
MAX_SKILL_FILE_BYTES = 20 * 1024 * 1024
MAX_SKILL_MD_BYTES = 256 * 1024
# Agent Skill 开放标准：description 必填，1–1024 字符
DESCRIPTION_MAX_CHARS = 1024
MAX_PATH_DEPTH = 8
MAX_CANDIDATES = 200
STAGING_TTL_SECONDS = 3600

# 安装时 id 必须是安全的小写 slug；删除/读取沿用目录名安全校验
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_ALLOWED_ROLES = frozenset({"master", "worker", "lite", "workflow"})
# 已知接口名：接口档案随接入端 import 注册，但安装技能时 CLI/未启用接口的档案
# 可能尚未注册；这里保留静态清单，避免把合法技能误判为非法。
_KNOWN_INTERFACES = frozenset({"web", "qq", "wechat", "email", "cli", "agent"})

_WINDOWS_RESERVED = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class SkillInstallError(Exception):
    """技能安装的可读错误；web 层按 status/code 映射响应。"""

    def __init__(self, message: str, *, status: int = 400, code: str = "invalid"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


def _lock_for(workspace_uuid: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(workspace_uuid or "", threading.Lock())


def skills_dir(workspace_uuid: str) -> Path:
    return Path(skills_catalog.workspace_skills_dir(workspace_uuid))


def staging_root(workspace_uuid: str) -> Path:
    return skills_dir(workspace_uuid).parent / "tmp" / "skills"


# ─── 地址解析 ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SkillAddress:
    kind: str  # github | zip
    url: str
    owner: str = ""
    repo: str = ""
    ref: str = "HEAD"
    subpath: str = ""


def _normalize_subpath(value: str) -> str:
    value = value.replace("\\", "/").strip("/")
    if not value:
        return ""
    parts = []
    for part in value.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise SkillInstallError("地址中的子目录不能包含 ..")
        if re.match(r"^[A-Za-z]:", part):
            raise SkillInstallError("地址中的子目录不能是绝对路径")
        parts.append(part)
    if len(parts) > MAX_PATH_DEPTH:
        raise SkillInstallError("地址中的子目录层级过深")
    return "/".join(parts)


def parse_address(address: str) -> SkillAddress:
    """解析用户输入的地址：GitHub 仓库/子目录，或任意 HTTP(S) ZIP。"""
    raw = (address or "").strip()
    if not raw:
        raise SkillInstallError("请输入技能地址", code="invalid_address")

    try:
        parsed = urlsplit(raw)
    except ValueError as e:
        raise SkillInstallError("地址格式不正确", code="invalid_address") from e
    if parsed.scheme.lower() not in ("http", "https"):
        raise SkillInstallError("地址只支持 http:// 或 https://", code="invalid_address")
    if not parsed.netloc:
        raise SkillInstallError("地址缺少主机名", code="invalid_address")
    if "@" in parsed.netloc:
        raise SkillInstallError("地址不能包含账号密码", code="invalid_address")

    host = (parsed.hostname or "").lower()
    if host not in ("github.com", "www.github.com"):
        return SkillAddress("zip", raw)

    segments = [unquote(s) for s in parsed.path.split("/") if s]
    if len(segments) < 2:
        raise SkillInstallError(
            "GitHub 地址格式应为 github.com/<owner>/<repo> 或 /tree/<分支>/<子目录>",
            code="invalid_address",
        )
    owner, repo = segments[0], segments[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if (
        not _GITHUB_REPO_RE.match(owner)
        or not _GITHUB_REPO_RE.match(repo)
        or owner in (".", "..")
        or repo in (".", "..")
    ):
        raise SkillInstallError("GitHub 仓库名不合法", code="invalid_address")

    if len(segments) == 2:
        return SkillAddress("github", raw, owner, repo, "HEAD", "")

    action = segments[2]
    if action == "tree":
        if len(segments) < 4 or not segments[3]:
            raise SkillInstallError("GitHub tree 地址缺少分支名", code="invalid_address")
        return SkillAddress(
            "github", raw, owner, repo, segments[3],
            _normalize_subpath("/".join(segments[4:])),
        )
    if action in ("archive", "releases"):
        return SkillAddress("zip", raw)
    raise SkillInstallError(
        "GitHub 地址请使用仓库首页、/tree/<分支>/<子目录> 或 archive/releases ZIP 链接",
        code="invalid_address",
    )


def _download_urls(addr: SkillAddress) -> list[str]:
    if addr.kind == "zip":
        return [addr.url]
    ref = quote(addr.ref, safe="")
    archive = f"https://github.com/{addr.owner}/{addr.repo}/archive/{ref}.zip"
    # 直连 codeload 优先，失败依次尝试 GitHub 归档与国内代理镜像
    return [
        f"https://codeload.github.com/{addr.owner}/{addr.repo}/zip/{ref}",
        archive,
        f"https://gh-proxy.com/{archive}",
        f"https://ghfast.top/{archive}",
        f"https://ghproxy.net/{archive}",
    ]


def _download_to(url: str, dest: Path) -> None:
    headers = {"User-Agent": "cili-skill-install"}
    timeout = httpx.Timeout(120.0, connect=10.0)
    try:
        with httpx.Client(
            follow_redirects=True, max_redirects=5, timeout=timeout, headers=headers
        ) as client, client.stream("GET", url) as resp:
            if resp.status_code in (401, 403, 404):
                raise SkillInstallError(
                    f"HTTP {resp.status_code}（私有仓库暂不支持）",
                    code="download_failed",
                )
            resp.raise_for_status()
            if resp.url.scheme not in ("http", "https"):
                raise SkillInstallError("下载地址重定向到了非 HTTP(S) 协议", code="download_failed")
            length = resp.headers.get("content-length")
            if length and length.isdigit() and int(length) > MAX_DOWNLOAD_BYTES:
                raise SkillInstallError("下载内容超过 64 MB 上限", code="too_large")

            total = 0
            with open(dest, "wb") as f:
                for chunk in resp.iter_bytes(64 * 1024):
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise SkillInstallError("下载内容超过 64 MB 上限", code="too_large")
                    f.write(chunk)
    except SkillInstallError:
        raise
    except Exception as e:  # httpx.InvalidURL / 编码异常等，统一转成可读错误
        raise SkillInstallError(f"下载失败：{e}", code="download_failed") from e

    if not dest.is_file() or dest.stat().st_size == 0:
        raise SkillInstallError("下载内容为空", code="download_failed")


def _download_zip(addr: SkillAddress, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    for url in _download_urls(addr):
        try:
            _download_to(url, dest)
        except SkillInstallError as e:
            if e.code == "too_large":
                raise
            errors.append(e.message)
            dest.unlink(missing_ok=True)
            continue
        if not zipfile.is_zipfile(dest):
            errors.append("返回内容不是有效的 ZIP")
            dest.unlink(missing_ok=True)
            continue
        return
    detail = "；".join(errors[-3:]) if errors else "没有可用地址"
    raise SkillInstallError(f"技能下载失败：{detail}", code="download_failed")


# ─── ZIP 校验与解压 ──────────────────────────────────────────────────


def _validate_zip_name(raw_name: str) -> list[str]:
    """校验 zip 条目路径，返回规范化后的路径分段。"""
    name = raw_name.replace("\\", "/")
    if "\x00" in name:
        raise SkillInstallError("ZIP 包含非法文件名（空字符）", code="invalid_archive")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise SkillInstallError("ZIP 包含绝对路径", code="invalid_archive")

    parts = [p for p in name.split("/") if p not in ("", ".")]
    if len(parts) > MAX_PATH_DEPTH + 1:
        raise SkillInstallError("ZIP 目录层级过深", code="invalid_archive")
    for part in parts:
        if part == "..":
            raise SkillInstallError("ZIP 包含 ../ 路径穿越", code="invalid_archive")
        if part.endswith((" ", ".")):
            raise SkillInstallError(f"ZIP 包含 Windows 非法文件名：{part!r}", code="invalid_archive")
        if part.split(".")[0].upper() in _WINDOWS_RESERVED:
            raise SkillInstallError(f"ZIP 包含 Windows 保留文件名：{part!r}", code="invalid_archive")
        if len(part) > 255:
            raise SkillInstallError("ZIP 包含过长文件名", code="invalid_archive")
    if any(part.lower() == ".git" for part in parts):
        raise SkillInstallError("ZIP 不能包含 .git 目录", code="invalid_archive")
    return parts


def _is_reparse_point(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    flag = getattr(stat_mod, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(attrs & flag)


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    root = os.path.realpath(dest_dir)
    seen: set[str] = set()
    total_bytes = 0

    entry_count = 0
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for info in zf.infolist():
                parts = _validate_zip_name(info.filename)
                if not parts:
                    continue
                key = "/".join(parts).casefold()
                if key in seen:
                    raise SkillInstallError("ZIP 包含重复路径（大小写冲突）", code="invalid_archive")
                seen.add(key)

                entry_count += 1
                if entry_count > MAX_SKILL_FILES:
                    raise SkillInstallError("ZIP 条目数超过 1000 上限", code="too_large")
                if info.flag_bits & 0x1:
                    raise SkillInstallError("不支持加密 ZIP", code="invalid_archive")
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat_mod.S_ISLNK(mode):
                    raise SkillInstallError("ZIP 包含符号链接", code="invalid_archive")

                if info.is_dir():
                    target = dest_dir.joinpath(*parts)
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                if info.file_size > MAX_SKILL_FILE_BYTES:
                    raise SkillInstallError("ZIP 内单个文件超过 20 MB", code="too_large")
                total_bytes += info.file_size
                if total_bytes > MAX_SKILL_BYTES:
                    raise SkillInstallError("ZIP 解压后超过 50 MB 上限", code="too_large")

                target = dest_dir.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)

                if not is_path_within(os.path.realpath(target), root):
                    raise SkillInstallError("ZIP 解压路径越界", code="invalid_archive")
    except zipfile.BadZipFile as e:
        raise SkillInstallError("ZIP 文件损坏或格式不支持", code="invalid_archive") from e
    except OSError as e:
        raise SkillInstallError(f"ZIP 解压失败：{e}", code="invalid_archive") from e

    _ensure_no_links(dest_dir)


def _ensure_no_links(root: Path) -> None:
    """解压后再查一遍符号链接/junction，防止平台差异漏网。"""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            if path.is_symlink() or _is_reparse_point(path):
                raise SkillInstallError(f"技能包包含链接：{name}", code="invalid_archive")


def _content_root(extract_dir: Path) -> Path:
    """剥掉归档/压缩包唯一的顶层目录（GitHub 归档形如 repo-main/）。"""
    entries = [p for p in extract_dir.iterdir() if p.name != "__MACOSX"]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return extract_dir


# ─── 候选枚举与校验 ──────────────────────────────────────────────────


def _find_skill_dirs(base: Path) -> list[Path]:
    if not base.is_dir():
        return []
    found: list[Path] = []
    skip = {".git", "__pycache__", "node_modules", ".venv", "venv"}
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in skip)
        depth = len(Path(dirpath).relative_to(base).parts)
        if depth > MAX_PATH_DEPTH:
            dirnames[:] = []
            continue
        if any(name.lower() == "skill.md" for name in filenames):
            found.append(Path(dirpath))
            dirnames[:] = []
            if len(found) >= MAX_CANDIDATES:
                break
    return found


def _read_skill_md(skill_dir: Path) -> tuple[str | None, str]:
    for name in ("skill.md", "SKILL.md"):
        path = skill_dir / name
        if not path.is_file():
            continue
        try:
            if path.stat().st_size > MAX_SKILL_MD_BYTES:
                return None, "skill.md 超过 256 KB"
            return path.read_text(encoding="utf-8"), ""
        except (OSError, UnicodeDecodeError) as e:
            return None, f"skill.md 无法按 UTF-8 读取：{e}"
    return None, "缺少 skill.md / SKILL.md"


def _dir_stats(path: Path) -> tuple[int, int, bool]:
    files = 0
    total = 0
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in filenames:
            try:
                st = (Path(dirpath) / name).stat()
            except OSError:
                continue
            files += 1
            total += st.st_size
            if files > MAX_SKILL_FILES or total > MAX_SKILL_BYTES:
                return files, total, True
    return files, total, False


def _suggest_id(raw: str) -> str:
    value = (raw or "").strip().lower()
    value = re.sub(r"[^a-z0-9_-]+", "-", value)
    return value.strip("-_")[:64]


def _inspect_candidate(skill_dir: Path, content_root: Path, workspace_uuid: str,
                       fallback_id: str, explicit_id: str | None = None) -> dict:
    errors: list[str] = []
    content, md_error = _read_skill_md(skill_dir)
    if md_error:
        errors.append(md_error)
        meta: dict = {}
    else:
        meta = skills_catalog._parse_skill_frontmatter(content or "")

    name = str(meta.get("name") or "").strip()
    description = str(meta.get("description") or "").strip()
    if not name:
        errors.append("frontmatter 缺少 name")
    if not description:
        errors.append("frontmatter 缺少 description")
    elif len(description) > DESCRIPTION_MAX_CHARS:
        errors.append(f"description 超过 {DESCRIPTION_MAX_CHARS} 字符（Agent Skill 规范上限）")

    roles = skills_catalog._as_frontmatter_list(meta.get("roles")) if meta.get("roles") else []
    unknown_roles = [r for r in roles if r not in _ALLOWED_ROLES]
    if unknown_roles:
        errors.append(f"未知角色：{', '.join(unknown_roles)}")

    interfaces = (
        skills_catalog._as_frontmatter_list(meta.get("interfaces"))
        if meta.get("interfaces") else []
    )
    known_interfaces = _KNOWN_INTERFACES | registered_profile_names()
    unknown_interfaces = [i for i in interfaces if i not in known_interfaces]
    if unknown_interfaces:
        errors.append(f"未知接口：{', '.join(unknown_interfaces)}")

    files, total_bytes, oversized = _dir_stats(skill_dir)
    if oversized:
        errors.append("技能目录超过 1000 个文件或 50 MB")

    base_id = explicit_id
    if base_id is None:
        base_id = skill_dir.name if skill_dir != content_root else fallback_id
    suggested = _suggest_id(base_id)
    candidate_id = (base_id or "").strip().lower()
    id_valid = bool(ID_RE.match(candidate_id))
    if not id_valid:
        errors.append(
            f"技能 id 不合法：{base_id!r}（需小写字母/数字/中划线，≤64 字符）"
        )

    rel_path = ""
    try:
        rel_path = skill_dir.relative_to(content_root).as_posix()
    except ValueError:
        errors.append("技能目录不在下载内容范围内")

    warnings: list[str] = []
    if id_valid:
        if (skills_dir(workspace_uuid) / candidate_id).exists():
            warnings.append("exists")
        if (Path(skills_catalog.SKILLS_DIR) / candidate_id).exists():
            warnings.append("shadows_builtin")

    return {
        "path": rel_path,
        "id": candidate_id,
        "suggested_id": suggested,
        "id_valid": id_valid,
        "name": name,
        "description": description,
        "roles": roles,
        "interfaces": interfaces,
        "files": files,
        "bytes": total_bytes,
        "valid": not errors,
        "error": "；".join(errors),
        "warnings": warnings,
    }


# ─── staging ─────────────────────────────────────────────────────────


def _cleanup_stale(workspace_uuid: str) -> None:
    root = staging_root(workspace_uuid)
    if not root.is_dir():
        return
    now = time.time()
    for child in root.iterdir():
        try:
            if child.is_dir() and now - child.stat().st_mtime > STAGING_TTL_SECONDS:
                shutil.rmtree(child, ignore_errors=True)
        except OSError:
            continue


def preview(workspace_uuid: str, address: str) -> dict:
    """下载并解析地址，返回 staging token 与候选技能列表（不落位）。"""
    addr = parse_address(address)
    _cleanup_stale(workspace_uuid)

    token = secrets.token_hex(8)
    staging = staging_root(workspace_uuid) / token
    try:
        src = staging / "src"
        src.mkdir(parents=True)
        archive = staging / "archive.zip"
        _download_zip(addr, archive)
        _safe_extract_zip(archive, src)
        archive.unlink(missing_ok=True)

        content_root = _content_root(src)
        base = content_root
        if addr.subpath:
            base = content_root / Path(*addr.subpath.split("/"))
            if not is_path_within(os.path.realpath(base), os.path.realpath(content_root)):
                raise SkillInstallError("地址中的子目录越界", code="invalid_address")
            if not base.is_dir():
                raise SkillInstallError(
                    f"地址中的子目录不存在：{addr.subpath}", code="subpath_missing"
                )

        skill_dirs = _find_skill_dirs(base)
        if not skill_dirs:
            raise SkillInstallError(
                "地址中未找到技能（需要包含 skill.md 或 SKILL.md）", code="no_skill"
            )

        if addr.kind == "github":
            fallback_id = addr.repo
        elif content_root != src:
            # 压缩包只有单一顶层目录：目录名就是技能名，比 zip 文件名更准
            fallback_id = content_root.name
        else:
            fallback_id = Path(urlsplit(addr.url).path).stem
        candidates = [
            _inspect_candidate(d, content_root, workspace_uuid, fallback_id)
            for d in skill_dirs
        ]

        content_root_rel = ""
        if content_root != src:
            content_root_rel = content_root.relative_to(src).as_posix()
        atomic_write_json(staging / "meta.json", {
            "version": 1,
            "address": address,
            "created_at": time.time(),
            "content_root_rel": content_root_rel,
            "fallback_id": fallback_id,
            "candidates": candidates,
        })
        return {"token": token, "address": address, "candidates": candidates}
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _load_staging(workspace_uuid: str, token: str) -> tuple[Path, dict]:
    if not re.fullmatch(r"[0-9a-f]{16}", token or ""):
        raise SkillInstallError("无效的 staging token", code="invalid_token")
    staging = staging_root(workspace_uuid) / token
    meta_path = staging / "meta.json"
    if not meta_path.is_file():
        raise SkillInstallError("安装会话已过期，请重新解析地址", status=410, code="staging_expired")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            raise TypeError("staging meta 不是对象")
        created = float(meta.get("created_at") or 0)
    except (OSError, ValueError, TypeError) as e:
        raise SkillInstallError("安装会话数据损坏，请重新解析地址", status=410,
                                code="staging_expired") from e
    if time.time() - created > STAGING_TTL_SECONDS:
        shutil.rmtree(staging, ignore_errors=True)
        raise SkillInstallError("安装会话已过期，请重新解析地址", status=410, code="staging_expired")
    return staging, meta


def install(workspace_uuid: str, token: str, select: str = "",
            skill_id: str | None = None, overwrite: bool = False) -> dict:
    """把 preview 选中的候选安装到工作区技能目录。"""
    staging, meta = _load_staging(workspace_uuid, token)
    candidates = [c for c in (meta.get("candidates") or []) if isinstance(c, dict)]
    if not select:
        if len(candidates) != 1:
            raise SkillInstallError("请选择一个技能", code="invalid_candidate")
        selected = candidates[0]
    else:
        selected = next((c for c in candidates if c.get("path", "") == select), None)
    if selected is None:
        raise SkillInstallError("请选择一个技能", code="invalid_candidate")

    src_root = staging / "src"
    content_root = src_root
    rel_root = meta.get("content_root_rel") or ""
    if rel_root:
        content_root = content_root / Path(*rel_root.split("/"))
    if not is_path_within(os.path.realpath(content_root), os.path.realpath(src_root)):
        raise SkillInstallError("staging 路径越界，请重新解析地址", code="invalid_candidate")
    skill_dir = content_root
    if selected.get("path"):
        skill_dir = content_root / Path(*selected["path"].split("/"))
    if not is_path_within(os.path.realpath(skill_dir), os.path.realpath(content_root)):
        raise SkillInstallError("技能目录越界", code="invalid_candidate")

    candidate = _inspect_candidate(
        skill_dir, content_root, workspace_uuid,
        str(meta.get("fallback_id") or ""), explicit_id=skill_id,
    )
    if not candidate["valid"]:
        raise SkillInstallError(candidate["error"], code="invalid_candidate")

    final_id = candidate["id"]
    target = skills_dir(workspace_uuid) / final_id

    # 先在锁外复制到 staging，再在锁内检查冲突并 rename，缩短持锁时间
    tmp = staging / f"dest-{final_id}"
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    shutil.copytree(skill_dir, tmp)
    _ensure_no_links(tmp)

    with _lock_for(workspace_uuid):
        if target.exists():
            raise SkillInstallError(
                f"工作区已存在技能 {final_id}，请先删除旧技能", status=409, code="exists"
            )
        if (Path(skills_catalog.SKILLS_DIR) / final_id).exists() and not overwrite:
            raise SkillInstallError(
                f"技能 {final_id} 与内置技能同名，安装后将覆盖内置技能；请确认后重试",
                status=409, code="shadows_builtin",
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp, target)

    shutil.rmtree(staging, ignore_errors=True)
    return {
        "id": final_id,
        "name": candidate["name"],
        "description": candidate["description"],
        "source": "workspace",
    }


def delete(workspace_uuid: str, skill_id: str) -> None:
    """删除工作区技能；内置技能只读。"""
    if not _SAFE_ID_RE.match(skill_id or ""):
        raise SkillInstallError("技能 id 不合法", code="invalid_id")

    skills_root = skills_dir(workspace_uuid)
    target = skills_root / skill_id
    if not is_path_within(os.path.realpath(target), os.path.realpath(skills_root)):
        raise SkillInstallError("技能路径越界", code="invalid_id")

    with _lock_for(workspace_uuid):
        if target.exists() or target.is_symlink():
            if target.is_symlink() or _is_reparse_point(target):
                raise SkillInstallError("技能目录是链接，拒绝删除", code="invalid_id")
            if not target.is_dir():
                raise SkillInstallError("技能路径不是目录，拒绝删除", code="invalid_id")
            trash = staging_root(workspace_uuid) / f"trash-{secrets.token_hex(8)}"
            trash.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.replace(target, trash)
            except OSError:
                try:
                    shutil.rmtree(target)
                except OSError as e:
                    raise SkillInstallError(f"删除技能失败：{e}", status=500,
                                            code="delete_failed") from e
            else:
                shutil.rmtree(trash, ignore_errors=True)
            return
        if (Path(skills_catalog.SKILLS_DIR) / skill_id).exists():
            raise SkillInstallError("内置技能只读，不能删除", status=403, code="builtin_readonly")
        raise SkillInstallError("技能不存在", status=404, code="not_found")
