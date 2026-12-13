"""项目指令文件：加载、注入消息、类型判定。

纯确定性：只读磁盘，不联网、不调模型。
"""

from __future__ import annotations

import logging
import os
import re

logger = logging.getLogger(__name__)


# 支持的项目指令文件（按优先级排序）
PROJECT_INSTRUCTION_FILES = ["AGENTS.md", "agent.md", "CLAUDE.md", "claude.md"]


def find_project_instructions(cwd: str) -> str | None:
    """在工作区根目录搜索项目指令文件。

    按优先级搜索：AGENTS.md > agent.md > CLAUDE.md > claude.md
    找到第一个即返回。

    Args:
        cwd: 工作区根目录路径

    Returns:
        文件内容字符串，若未找到返回 None
    """
    if not cwd or not os.path.isdir(cwd):
        return None

    for filename in PROJECT_INSTRUCTION_FILES:
        filepath = os.path.join(cwd, filename)
        if os.path.isfile(filepath):
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    return f.read()
            except Exception as e:
                logger.warning(f"Failed to read {filepath}: {e}")
                continue
    return None


def build_instructions_message(cwd: str) -> dict | None:
    """构建项目指令消息（作为注入 user 消息）。

    使用 <system-reminder> 标签包装（区分于普通指令文本）。

    Args:
        cwd: 工作区根目录路径

    Returns:
        消息字典 {"role": "user", "content": "..."}，若未找到指令文件返回 None
    """
    content = find_project_instructions(cwd)
    if not content:
        return None

    return {
        "role": "user",
        "content": (
            "<system-reminder>\n"
            "Codebase and user instructions are shown below. "
            "Be sure to adhere to these instructions. "
            "IMPORTANT: These instructions OVERRIDE any default behavior and you MUST follow them exactly as written.\n\n"
            f"{content.strip()}\n"
            "</system-reminder>"
        )
    }


# ─── 类别判定 ───────────────────────────────────────────────────────

# 向导的五类；CATEGORIES 的 id 集合（组织托管的 org 不在其中）
_KNOWN_CATEGORIES = frozenset({"code", "study", "office", "research", "blank"})

# 旧模板抬头写的是中文名，反查用
_CATEGORY_NAMES = {
    "编程项目": "code",
    "学习项目": "study",
    "日常办公": "office",
    "科研项目": "research",
    "空白项目": "blank",
}

# 目录签名 → 类别。按顺序匹配，先命中先返回。
_DIR_SIGNATURES = (
    ("code", ("src", "tests", "test")),
    ("study", ("错题本", "学习资料", "练习", "学习计划", "教材", "笔记")),
    ("office", ("收件箱", "归档", "文档", "表格", "演示")),
    ("research", ("文献", "初稿", "输出", "数据", "实验")),
)

# 强清单：有这些文件基本可以确定是编程项目
CODE_MANIFESTS = (
    "pyproject.toml", "setup.py", "requirements.txt", "package.json",
    "Cargo.toml", "go.mod", "pom.xml", "build.gradle", "CMakeLists.txt",
    "Makefile", "justfile",
)

# 抬头写作「类别：编程项目；生成时间：…」——取到分隔符为止，
# 不加 ； 就会把「编程项目；生成时间：2026-01-01」整串当成类别名
_HEADER_CATEGORY_RE = re.compile(r"类别[：:]\s*([^\s；;。，,]+)")


def _declared_category(content: str | None) -> str:
    """从 AGENTS.md 头部读 ``类别：X``，反查成 id；读不到返回空串。"""
    if not content:
        return ""
    # 只看前 20 行：抬头在文件开头，避免正文里偶然出现的「类别」误判
    head = "\n".join(content.splitlines()[:20])
    match = _HEADER_CATEGORY_RE.search(head)
    if not match:
        return ""
    return _CATEGORY_NAMES.get(match.group(1).strip(), "")


def _signature_category(cwd: str) -> str:
    """按目录名 + 强清单推断类别；都不匹配返回空串。"""
    if not cwd or not os.path.isdir(cwd):
        return ""
    try:
        names = set(os.listdir(cwd))
    except OSError:
        return ""
    if any(manifest in names for manifest in CODE_MANIFESTS):
        return "code"
    for category, markers in _DIR_SIGNATURES:
        if any(marker in names for marker in markers):
            return category
    return ""


def detect_category(cwd: str, workspace_uuid: str = "") -> tuple[str, str]:
    """返回 ``(category, category_source)``。

    判定顺序：索引的 ``category`` → 文件头「类别：X」→ 目录签名 → blank。
    ``index-unknown`` 表示索引里有值但不属于向导五类（如组织托管的 ``org``）——
    回落成 blank 但调用方应询问用户，不要直接按空白项目写。
    """
    if workspace_uuid:
        from core.workspace.workspaces import get_workspace_meta

        meta = get_workspace_meta(workspace_uuid) or {}
        declared = str(meta.get("category") or "")
        if declared in _KNOWN_CATEGORIES:
            return declared, "index"
        if declared:
            return "blank", "index-unknown"

    from_header = _declared_category(find_project_instructions(cwd))
    if from_header:
        return from_header, "header"

    from_signature = _signature_category(cwd)
    if from_signature:
        return from_signature, "signature"

    return "blank", "none"
