"""重建入口：判定 → 抽取 → 渲染 → 写入，完整流程且幂等。"""

from __future__ import annotations

import difflib
import os

from .apply import (
    _read_text,
    _split_generated_tail,
    _write_text,
    apply_refresh,
    fill_slots,
    instruction_file,
    instruction_origin,
)
from .detect import detect_category
from .facts import extract_facts
from .render import START_MARK, _fmt_dir_stats, _managed_overview_body, render_agents_md

# ─── 重建入口 ───────────────────────────────────────────────────────


def _code_values(facts: dict) -> dict[str, str]:
    """>模板槽位 → 抽取到的值；抽不到的 key 不出现（保持「（待补）」）。"""
    values: dict[str, str] = {}
    if facts.get("entrypoints"):
        values["入口"] = "、".join(f"`{e}`" for e in facts["entrypoints"])
    if facts.get("dir_stats"):
        summary = _fmt_dir_stats(facts["dir_stats"])
        if summary:
            values["目录"] = summary
            values["目录职责"] = summary
    if facts.get("manifests"):
        values["清单"] = "、".join(f"`{m}`" for m in facts["manifests"])
    return values


def rebuild(
    cwd: str,
    workspace_uuid: str = "",
    *,
    mode: str = "auto",
    category: str = "",
    apply: bool = True,
) -> dict:
    """完整重建流程；``apply=False`` 只返回预览不改文件。

    ``mode``：``auto``（按现状决定）/ ``create``（只建不覆盖）/ ``refresh``（只刷新受管区）。
    ``auto`` 在类型判不准（``category_source`` 为 ``index-unknown`` / ``none``）时
    返回 ``changed: False``，由调用方询问用户，不擅自建文件。
    """
    cwd = str(cwd or "")
    if not os.path.isdir(cwd):
        return {"changed": False, "reason": "目录不存在", "category": "", "category_source": "none"}

    if category:
        category_source = "explicit"
    else:
        category, category_source = detect_category(cwd, workspace_uuid)

    from core.workspace.workspaces import get_workspace_meta

    meta = get_workspace_meta(workspace_uuid) if workspace_uuid else {}
    profile = (meta or {}).get("profile") or {}
    name = os.path.basename(os.path.normpath(cwd)) or "workspace"

    existing = instruction_file(cwd)
    content = _read_text(os.path.join(cwd, existing)) if existing else None
    origin = instruction_origin(content)

    if mode == "auto":
        if origin == "none":
            # 类型判不准时不擅自建文件：index-unknown（org 等非向导类型）与
            # none（连目录签名都没命中）都要先问用户。
            mode = "ask" if category_source in ("index-unknown", "none") else "create"
        elif origin == "wizard":
            mode = "refresh"
        else:
            mode = "user"

    facts = extract_facts(cwd, category, profile)
    values = _code_values(facts) if category == "code" else {}

    if mode == "ask":
        # 判不出类型：不建不改，把判定依据交回调用方去问用户
        return {
            "changed": False,
            "reason": "无法判断工作区类型，需用户确认后才建",
            "origin": origin, "category": category, "category_source": category_source,
        }

    if mode == "create":
        if existing:
            return {
                "changed": False, "reason": f"已存在 {existing}（create 不覆盖）",
                "file": existing, "origin": origin, "category": category,
                "category_source": category_source,
            }
        new_text = render_agents_md(
            category=category, name=name, profile=profile, facts=facts,
        )
        new_text, filled, pending = fill_slots(new_text, values)
        if apply:
            _write_text(os.path.join(cwd, "AGENTS.md"), new_text)
        return {
            "changed": True, "file": "AGENTS.md", "origin": "none", "category": category,
            "category_source": category_source, "filled_slots": filled,
            "pending_slots": pending, "diff_summary": f"新建 {len(new_text.splitlines())} 行",
        }

    if mode == "user":
        # 人工写的文件：不动，只报告它缺什么，由调用方询问用户
        _, _, pending = fill_slots(str(content or ""), {})
        return {
            "changed": False, "reason": "文件为人工编写，需用户确认后才改",
            "file": existing, "origin": origin, "category": category,
            "category_source": category_source, "pending_slots": pending,
        }

    # mode == "refresh"：只重写受管区 + 补槽位
    if content is None:
        return {
            "changed": False, "reason": "没有可刷新的文件", "category": category,
            "category_source": category_source,
        }

    updated, filled, pending = fill_slots(content, values)
    if category == "code":
        # 旧模板的「四条准则 / 语言约束 / 命令」等尾部小节被新结构取代：
        # 先摘掉这些生成器小节，再把受管区接上去，避免同名小节出现两次。
        # 已有受管区标记的文件不能再截——受管区里的「## 命令」会被当成旧小节，
        # 导致每次 refresh 都追加一节，破坏幂等。
        user_tail = ""
        if START_MARK.format(section="project-overview") not in updated:
            split = _split_generated_tail(updated)
            if split is not None:
                updated, user_tail = split
        body = _managed_overview_body(facts, profile)
        updated = apply_refresh(updated, "project-overview", body)
        if user_tail:
            # 摘出来的用户小节放回文件末尾，不能插在受管区中间
            updated = updated.rstrip("\n") + "\n\n" + user_tail + "\n"

    changed = updated != content
    if changed and apply:
        _write_text(os.path.join(cwd, existing), updated)
    return {
        "changed": changed, "file": existing, "origin": origin, "category": category,
        "category_source": category_source, "filled_slots": filled,
        "pending_slots": pending,
        "diff_summary": "\n".join(
            difflib.unified_diff(
                content.splitlines(), updated.splitlines(),
                lineterm="", n=0,
            )
        ) if changed else "",
    }
