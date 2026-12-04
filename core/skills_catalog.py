"""技能目录：扫描工作区 + 内置目录、解析 frontmatter、按角色/接口过滤。

技能根按优先级排列：工作区 ``{workspace}/.cili/skills/{id}/skill.md`` 在前，
内置 ``core/skills/{id}/skill.md`` 在后；同 id 时工作区覆盖内置。工作区技能
随工作区存放，安装即生效、删除即移除，不需要任何索引文件。

frontmatter 只消费 ``name`` / ``description`` / ``roles`` / ``interfaces``；
触发词、适用与排除边界一律写进 ``description``。
"""

from __future__ import annotations

import hashlib
import os
import re

from core import config as _config
from core.config import PROJECT_ROOT

# 内置技能目录（只读，随代码分发）
SKILLS_DIR = str(PROJECT_ROOT / "core" / "skills")

# 技能 id 同时是目录名：只允许安全字符（不允许路径分隔符 / 前导点）
_SKILL_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


def workspace_skills_dir(workspace_uuid: str = "") -> str:
    """工作区技能目录：``{workspace}/.cili/skills/``。"""
    return str(_config.get_workspace_data_dir(workspace_uuid) / "skills")


def skill_roots(workspace_uuid: str = "") -> list[tuple[str, str]]:
    """有序技能根：[(目录, 来源)]，工作区在前、内置在后。"""
    return [
        (workspace_skills_dir(workspace_uuid), "workspace"),
        (SKILLS_DIR, "builtin"),
    ]


def _skill_file(skill_dir: str) -> str | None:
    """技能目录下的入口文件：兼容 ``skill.md`` 与第三方常见的 ``SKILL.md``。"""
    for name in ("skill.md", "SKILL.md"):
        path = os.path.join(skill_dir, name)
        if os.path.isfile(path):
            return path
    return None


def _split_value(value: str):
    """内联值归一化：去行尾注释、引号剥离、``[a, b]`` 转列表。"""
    if not value.startswith(('"', "'")):
        # YAML 行尾注释要求 # 前有空白；URL 片段（#xxx）通常没有，不会被误切
        comment = value.find(" #")
        if comment != -1:
            value = value[:comment].rstrip()
    if value.startswith('"') and value.endswith('"'):
        return value[1:-1]
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1]
    if value.startswith("[") and value.endswith("]"):
        return [t.strip().strip('"').strip("'") for t in value[1:-1].split(",") if t.strip()]
    return value


def _parse_block_scalar(lines: list[str], start: int, style: str) -> tuple[str, int]:
    """解析 YAML 块标量（``>`` 折行 / ``|`` 保留换行）。

    Args:
        lines: frontmatter 内部行（不含定界符）。
        start: 第一个内容行的下标。
        style: ``>`` 或 ``|``。

    Returns:
        (值, 下一个待处理行下标)
    """
    block: list[str] = []
    i = start
    while i < len(lines):
        line = lines[i]
        if line.strip() == "":
            block.append("")
            i += 1
            continue
        if not line[0].isspace():
            break
        block.append(line)
        i += 1

    while block and block[-1] == "":
        block.pop()
    indents = [len(line) - len(line.lstrip(" ")) for line in block if line.strip()]
    cut = min(indents) if indents else 0
    dedented = [line[cut:] if len(line) >= cut else "" for line in block]

    if style == ">":
        parts: list[str] = []
        for line in dedented:
            if line == "":
                parts.append("\n")
            else:
                if parts and parts[-1] not in ("", "\n") and not parts[-1].endswith("\n"):
                    parts.append(" ")
                parts.append(line)
        return "".join(parts).strip(), i
    return "\n".join(dedented).strip("\n"), i


def _parse_skill_frontmatter(content: str) -> dict:
    """解析 skill.md 的 YAML frontmatter（最小实现，不引入 PyYAML）。

    支持：单行 ``key: value``、引号值、内联数组、YAML 列表块、块标量
    ``key: >`` / ``key: |``。未知字段原样保留，由调用方决定是否使用。

    Returns:
        解析结果；没有合法 frontmatter 时返回空 dict。
    """
    if content.startswith("\ufeff"):
        content = content[1:]
    if not content.startswith("---"):
        return {}

    lines = content.splitlines()
    if lines[0].rstrip() != "---":
        return {}

    end_idx = None
    for i in range(1, len(lines)):
        # 结束定界符必须在行首（避免块标量里缩进的 --- 被误判）
        if lines[i].rstrip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}

    frontmatter = lines[1:end_idx]
    result: dict = {}
    i = 0
    while i < len(frontmatter):
        line = frontmatter[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if line[0].isspace():
            # 块标量/列表块之外的缩进行是上一字段的续行；不当作新键解析
            i += 1
            continue
        if ":" not in line:
            i += 1
            continue

        key, raw = line.split(":", 1)
        key = key.strip()
        raw = raw.strip()

        if raw in (">", "|", ">-", "|-", ">+", "|+"):
            value, i = _parse_block_scalar(frontmatter, i + 1, raw[0])
            result[key] = value
            continue

        if raw == "":
            # YAML 列表块：roles:\n  - master\n  - worker
            items: list[str] = []
            j = i + 1
            while j < len(frontmatter):
                nxt = frontmatter[j].strip()
                if nxt.startswith("- "):
                    items.append(str(_split_value(nxt[2:].strip())))
                    j += 1
                elif nxt == "":
                    j += 1
                else:
                    break
            if items:
                result[key] = items
                i = j
            else:
                result[key] = ""
                i += 1
            continue

        result[key] = _split_value(raw)
        i += 1

    return result


def _as_frontmatter_list(value) -> list[str]:
    """frontmatter 列表字段归一化：list 或逗号分隔字符串 → str 列表。"""
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [s.strip() for s in str(value).split(",") if s.strip()]


def _visible_for(meta: dict, role: str, interface: str | None = None) -> bool:
    """frontmatter roles + interfaces 过滤：缺省视为全部可见。

    ``interfaces`` 语义：声明了 ``interfaces`` 的技能只在列出的接口可见。
    接口未声明（None：cron 回合 / 未设置接口的交互回合 / 子代理）时一律
    不可见——宁缺勿猜，与 ``interface_caps`` 的未声明语义一致。

    roles 维度语义与原 ``_visible_for_role`` 相同（内置技能只声明 master/worker/lite）。
    ``workflow`` 监督者与 master 同级，技能可见性沿用 master 的声明。
    """
    effective_role = "master" if role == "workflow" else role
    roles = meta.get("roles")
    if roles:
        declared = _as_frontmatter_list(roles)
        # 显式声明 workflow 的技能也应可见（不能只认别名后的 master）
        if effective_role not in declared and role not in declared:
            return False
    interfaces = meta.get("interfaces")
    if interfaces and (interface is None or interface not in _as_frontmatter_list(interfaces)):
        return False
    return True


def _iter_skill_entries(workspace_uuid: str = ""):
    """按优先级遍历技能条目（工作区覆盖内置），不做角色/接口过滤。

    Yields:
        (id, skill_dir, skill_file, source, meta)
    """
    seen: set[str] = set()
    for root, source in skill_roots(workspace_uuid):
        if not os.path.isdir(root):
            continue
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            continue
        for entry in entries:
            if entry in seen or not _SKILL_ID_RE.match(entry):
                continue
            skill_dir = os.path.join(root, entry)
            if not os.path.isdir(skill_dir):
                continue
            skill_file = _skill_file(skill_dir)
            if skill_file is None:
                continue
            seen.add(entry)

            try:
                with open(skill_file, encoding="utf-8") as f:
                    meta = _parse_skill_frontmatter(f.read())
            except OSError:
                continue
            yield entry, skill_dir, skill_file, source, meta


def list_skills(role: str, interface: str | None = None,
                workspace_uuid: str = "") -> list[dict]:
    """扫描技能根，返回对 role/interface 可见的技能。

    同 id 时工作区覆盖内置；工作区条目即使对当前角色不可见，也会挡住同名
    内置技能（覆盖关系与可见性无关）。

    Returns:
        list of dicts with: id, name, description, source。
    """
    return [
        {
            "id": entry,
            "name": meta.get("name", entry),
            "description": meta.get("description", ""),
            "source": source,
        }
        for entry, _dir, _file, source, meta in _iter_skill_entries(workspace_uuid)
        if _visible_for(meta, role, interface)
    ]


_CJK_ONLY_RE = re.compile(r"^[一-鿿]+$")


def _query_tokens(query: str) -> list[tuple[str, bool]]:
    """查询切词：返回 ``(词, 是否为中文 2 字块)``。

    中文没有空格，用户常把「帮我做个课件」整段当查询；补 2 字块后
    「课件」能命中技能。切块只算弱信号：否则「做个」「帮我」会把
    「做个表」「帮我推敲」的技能全带出来，噪声压过真正匹配。
    """
    tokens: dict[str, bool] = {}
    for raw in re.split(r"[\s_\-/]+", query.lower()):
        if not raw:
            continue
        tokens[raw] = False
        if len(raw) > 2 and _CJK_ONLY_RE.match(raw):
            # 只取完整的 2 字块；丢掉尾部单字（「个」「的」会命中几乎所有描述）
            for i in range(0, len(raw) - 1, 2):
                tokens.setdefault(raw[i:i + 2], True)
    return list(tokens.items())


def _contains(haystack: str, token: str) -> bool:
    """英文/数字按词边界匹配，中文按子串匹配。

    ``pr`` 不能匹配 ``processing``，否则「审 PR」会把文件处理技能排到前面。
    """
    if token.isascii() and token.isalnum():
        return re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", haystack) is not None
    return token in haystack


def search_skills(role: str, query: str, interface: str | None = None,
                  workspace_uuid: str = "", limit: int = 5) -> list[dict]:
    """按关键词检索角色可见技能（name / id / description）。

    技能清单不常驻系统提示，模型用这个接口发现技能。任一切词命中即可，
    命中字段越核心、出现次数越多得分越高；返回得分最高的 ``limit`` 个。
    """
    tokens = _query_tokens(query or "")
    if not tokens:
        return []

    # 只靠 2 字块命中的技能得分低于阈值就丢弃，避免「做个/帮我」误伤
    min_score = 12

    scored: list[tuple[int, dict]] = []
    for skill in list_skills(role, interface, workspace_uuid):
        name = str(skill.get("name") or "").lower()
        skill_id = str(skill.get("id") or "").lower()
        description = str(skill.get("description") or "").lower()

        score = 0
        for token, is_chunk in tokens:
            if token == skill_id or token == name:
                score += 25 if is_chunk else 100
            elif _contains(name, token):
                score += 15 if is_chunk else 40
            elif _contains(skill_id, token):
                score += 12 if is_chunk else 30
            elif _contains(description, token):
                base = 8 if is_chunk else 15
                count = description.count(token)
                bonus = min(count - 1, 3) * (2 if is_chunk else 3)
                score += base + bonus
        if score >= min_score:
            scored.append((score, skill))

    scored.sort(key=lambda item: (-item[0], item[1]["id"]))
    return [skill for _, skill in scored[:limit]]


def list_all_skills(workspace_uuid: str = "") -> list[dict]:
    """管理面列表：不过滤角色/接口，返回全部技能及元数据。"""
    return [
        {
            "id": entry,
            "name": meta.get("name", entry),
            "description": meta.get("description", ""),
            "roles": _as_frontmatter_list(meta.get("roles")) if meta.get("roles") else [],
            "interfaces": (
                _as_frontmatter_list(meta.get("interfaces"))
                if meta.get("interfaces") else []
            ),
            "source": source,
        }
        for entry, _dir, _file, source, meta in _iter_skill_entries(workspace_uuid)
    ]


def get_skill(skill_id: str, workspace_uuid: str = "") -> dict | None:
    """管理面读取：按优先级解析技能，不按角色/接口过滤。

    Returns:
        {id, content, dir, file, source, meta}；不存在时 None。
    """
    if not _SKILL_ID_RE.match(skill_id):
        return None

    for root, source in skill_roots(workspace_uuid):
        skill_dir = os.path.join(root, skill_id)
        skill_file = _skill_file(skill_dir)
        if skill_file is None:
            continue
        try:
            with open(skill_file, encoding="utf-8") as f:
                content = f.read()
        except OSError:
            return None
        return {
            "id": skill_id,
            "content": content,
            "dir": skill_dir,
            "file": skill_file,
            "source": source,
            "meta": _parse_skill_frontmatter(content),
        }
    return None


def resolve_skill(skill_id: str, role: str, interface: str | None = None,
                  workspace_uuid: str = "") -> dict | None:
    """按优先级解析技能，返回内容与落点。

    Returns:
        {id, content, dir, file, source}；不存在或对当前角色不可见时 None。
    """
    entry = get_skill(skill_id, workspace_uuid)
    if entry is None or not _visible_for(entry["meta"], role, interface):
        return None
    return {
        "id": entry["id"],
        "content": entry["content"],
        "dir": entry["dir"],
        "file": entry["file"],
        "source": entry["source"],
    }


def list_skill_files(skill_dir: str, limit: int = 200) -> list[str]:
    """技能目录内的相对文件清单（管理面展示用）。"""
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(skill_dir):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        for name in filenames:
            rel = os.path.relpath(os.path.join(dirpath, name), skill_dir)
            files.append(rel.replace(os.sep, "/"))
    files.sort()
    return files[:limit]


def read_skill(role: str, skill_id: str, interface: str | None = None,
               workspace_uuid: str = "") -> str | None:
    """按目录名读取技能完整内容（工作区优先，内置兜底）。

    Returns:
        skill.md 全文；不存在或对 role/interface 不可见时 None。
    """
    resolved = resolve_skill(skill_id, role, interface, workspace_uuid)
    return resolved["content"] if resolved else None


def workspace_skills_fingerprint(workspace_uuid: str = "") -> str:
    """工作区技能指纹：目录下技能 id + skill.md mtime/size 的短哈希。

    用作 prompt skills 段缓存 key 的一部分：安装/删除/编辑技能后指纹变化，
    下一回合自动重建列表，不需要重启或显式清缓存。
    """
    root = workspace_skills_dir(workspace_uuid)
    parts: list[str] = []
    try:
        for entry in sorted(os.listdir(root)):
            if not _SKILL_ID_RE.match(entry):
                continue
            skill_dir = os.path.join(root, entry)
            if not os.path.isdir(skill_dir):
                continue
            skill_file = _skill_file(skill_dir)
            if skill_file is None:
                continue
            stat = os.stat(skill_file)
            parts.append(f"{entry}:{stat.st_mtime_ns}:{stat.st_size}")
    except OSError:
        pass
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:12]
