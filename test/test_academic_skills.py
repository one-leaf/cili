"""学术技能测试：frontmatter、大小预算、资源完整性、检索路由。"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

import core.skills_catalog as catalog

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "core" / "skills"

ACADEMIC = {
    "academic-writing": {
        "name": "论文写作",
        "references": [
            "references/structure.md",
            "references/citation_styles.md",
            "references/writing_quality.md",
            "references/integrity.md",
            "references/revision.md",
            "references/modes.md",
            "references/submission_checklist.md",
        ],
        "templates": [
            "templates/outline.md",
            "templates/research_proposal.md",
            "templates/revision_response.md",
            "templates/ai_disclosure.md",
            "templates/bilingual_abstract.md",
            "templates/declarations.md",
            "templates/pre_submission_review.md",
        ],
    },
    "citation-check": {
        "name": "引用核查",
        "references": [
            "references/matching_rules.md",
            "references/sources.md",
            "references/limitations.md",
            "references/claim_audit.md",
        ],
        "scripts": [
            "scripts/citation_check.py",
            "scripts/citation_format.py",
            "scripts/manuscript_audit.py",
        ],
    },
    "literature-review": {
        "name": "文献综述",
        "references": [
            "references/search_strategies.md",
            "references/evidence_table.md",
            "references/synthesis.md",
            "references/prisma_informed.md",
        ],
        "scripts": ["scripts/literature_search.py"],
    },
}


def _skill_file(skill_id: str) -> Path:
    return SKILLS / skill_id / "skill.md"


def _content(skill_id: str) -> str:
    return _skill_file(skill_id).read_text(encoding="utf-8")


@pytest.mark.parametrize("skill_id", ACADEMIC)
def test_skill_files_use_lowercase(skill_id):
    """内置技能统一小写 skill.md，跟随仓库约定。

    Windows 文件系统大小写不敏感，不能用 Path.exists() 判断；
    必须看目录项的真实大小写。
    """
    names = os.listdir(SKILLS / skill_id)
    assert "skill.md" in names
    assert "SKILL.md" not in names


@pytest.mark.parametrize("skill_id", ACADEMIC)
def test_frontmatter_contract(skill_id):
    meta = catalog._parse_skill_frontmatter(_content(skill_id))
    assert meta.get("name") == ACADEMIC[skill_id]["name"]
    assert meta.get("roles") == ["master"]
    description = str(meta.get("description") or "")
    assert description
    assert len(description) <= 1024, "description 超过 Agent Skill 安装规范上限"
    assert "Use when" in description


@pytest.mark.parametrize("skill_id", ACADEMIC)
def test_size_budget(skill_id):
    """SKILL.md 保持小体量，避免 cili 工具输出外置后首读被截断。"""
    assert len(_content(skill_id).encode("utf-8")) <= 10_000
    for rel in ACADEMIC[skill_id].get("references", []):
        path = SKILLS / skill_id / rel
        assert path.is_file(), f"缺少 {skill_id}/{rel}"
        assert path.stat().st_size <= 8 * 1024, f"{skill_id}/{rel} 超过 8 KB"


@pytest.mark.parametrize("skill_id", ACADEMIC)
def test_required_assets(skill_id):
    for rel in ACADEMIC[skill_id].get("references", []) + ACADEMIC[skill_id].get(
        "templates", []
    ) + ACADEMIC[skill_id].get("scripts", []):
        assert (SKILLS / skill_id / rel).is_file(), f"缺少 {skill_id}/{rel}"


def _iter_text_files(skill_id: str):
    for path in (SKILLS / skill_id).rglob("*"):
        if path.is_file() and path.suffix.lower() in {".md", ".py", ".json", ".csv"}:
            yield path


@pytest.mark.parametrize("skill_id", ACADEMIC)
def test_cili_native_paths(skill_id):
    """技能目录不出现 Claude Code 专有路径或 python3。"""
    for path in _iter_text_files(skill_id):
        content = path.read_text(encoding="utf-8")
        assert "${CLAUDE_PLUGIN_ROOT}" not in content, path
        assert ".claude/" not in content, path
        assert not re.search(r"\bpython3\b", content), path


@pytest.mark.parametrize("skill_id", ACADEMIC)
def test_clean_room_no_ars_branding(skill_id):
    """清洁室实现不借用 ARS 名称或背书表述。"""
    for path in _iter_text_files(skill_id):
        content = path.read_text(encoding="utf-8")
        assert "academic-research-skills" not in content.lower(), path
        assert not re.search(r"\bARS\b", content), path
        assert "Academic Research Skills" not in content, path


@pytest.mark.parametrize("skill_id", ACADEMIC)
def test_master_only_visibility(skill_id):
    master = {s["id"] for s in catalog.list_skills("master")}
    lite = {s["id"] for s in catalog.list_skills("lite")}
    assert skill_id in master
    assert skill_id not in lite


@pytest.mark.parametrize(
    "query, expected",
    [
        ("写论文", "academic-writing"),
        ("论文提纲", "academic-writing"),
        ("开题报告", "academic-writing"),
        ("文献综述", "literature-review"),
        ("研究现状", "literature-review"),
        ("系统综述", "literature-review"),
        ("证据表", "literature-review"),
        ("引用核查", "citation-check"),
        ("查参考文献", "citation-check"),
        ("DOI", "citation-check"),
    ],
)
def test_search_routing(query, expected):
    hits = [s["id"] for s in catalog.search_skills("master", query)]
    assert expected in hits, f"查询 {query!r} 未命中 {expected}，实际: {hits}"


def test_research_query_unchanged():
    """加入学术技能后，通用调研仍由 research 承接。"""
    hits = [s["id"] for s in catalog.search_skills("master", "调研")]
    assert hits and hits[0] == "research"