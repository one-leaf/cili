"""工作区技能目录测试：多根扫描、工作区覆盖、frontmatter 增强、缓存指纹。"""

from __future__ import annotations

import os

import pytest

import core.skills_catalog as catalog


def _write_skill(root, skill_id, *, name="Demo", description="demo skill",
                 roles=None, filename="skill.md", body="body", extra=""):
    skill_dir = root / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    frontmatter = f"---\nname: {name}\ndescription: {description}\n"
    if roles:
        frontmatter += f"roles: {roles}\n"
    frontmatter += extra + "---\n" + body
    (skill_dir / filename).write_text(frontmatter, encoding="utf-8")
    return skill_dir


@pytest.fixture
def roots(tmp_path, monkeypatch):
    """隔离内置根与工作区根，避免读到真实技能目录。"""
    builtin = tmp_path / "builtin"
    workspace = tmp_path / "workspace"
    builtin.mkdir()
    workspace.mkdir()
    monkeypatch.setattr(catalog, "SKILLS_DIR", str(builtin))
    monkeypatch.setattr(catalog, "workspace_skills_dir", lambda workspace_uuid="": str(workspace))
    return builtin, workspace


class TestDiscovery:
    def test_merges_workspace_and_builtin_with_source(self, roots):
        builtin, workspace = roots
        _write_skill(builtin, "excel", name="Excel")
        _write_skill(workspace, "report", name="周报")

        skills = catalog.list_skills("master")
        by_id = {s["id"]: s for s in skills}
        assert by_id["excel"]["source"] == "builtin"
        assert by_id["report"]["source"] == "workspace"
        # 工作区技能排在前面
        assert [s["id"] for s in skills] == ["report", "excel"]

    def test_workspace_overrides_same_id(self, roots):
        builtin, workspace = roots
        _write_skill(builtin, "demo", name="Builtin Demo", body="builtin-body")
        _write_skill(workspace, "demo", name="Workspace Demo", body="workspace-body")

        skills = catalog.list_skills("master")
        assert len([s for s in skills if s["id"] == "demo"]) == 1
        skill = next(s for s in skills if s["id"] == "demo")
        assert skill["name"] == "Workspace Demo"
        assert skill["source"] == "workspace"

        assert "workspace-body" in catalog.read_skill("master", "demo")

    def test_workspace_override_shadows_builtin_even_when_role_hidden(self, roots):
        builtin, workspace = roots
        _write_skill(builtin, "demo", name="Builtin Demo")
        _write_skill(workspace, "demo", name="Worker Only", roles="[worker]")

        assert "demo" not in {s["id"] for s in catalog.list_skills("master")}
        assert catalog.read_skill("master", "demo") is None
        assert "demo" in {s["id"] for s in catalog.list_skills("worker")}

    def test_uppercase_skill_md_is_discovered(self, roots):
        _, workspace = roots
        _write_skill(workspace, "upper", filename="SKILL.md")
        ids = {s["id"] for s in catalog.list_skills("master")}
        assert "upper" in ids

    def test_invalid_directory_names_are_skipped(self, roots):
        _, workspace = roots
        _write_skill(workspace, "bad.id")
        ids = {s["id"] for s in catalog.list_skills("master")}
        assert "bad.id" not in ids

    def test_workspace_dir_missing_is_ignored(self, roots, monkeypatch, tmp_path):
        builtin, _ = roots
        _write_skill(builtin, "demo")
        missing = tmp_path / "missing"
        monkeypatch.setattr(catalog, "workspace_skills_dir", lambda workspace_uuid="": str(missing))
        assert [s["id"] for s in catalog.list_skills("master")] == ["demo"]

    def test_interface_filter_applies_to_workspace(self, roots):
        _, workspace = roots
        _write_skill(workspace, "web-only", extra="interfaces: [web]\n")
        assert "web-only" in {s["id"] for s in catalog.list_skills("master", "web")}
        assert "web-only" not in {s["id"] for s in catalog.list_skills("master", "qq")}
        assert "web-only" not in {s["id"] for s in catalog.list_skills("master", None)}


class TestRoleVisibility:
    def test_workflow_follows_master_and_accepts_literal_role(self):
        """workflow 可见 master 声明的技能，也接受显式 workflow 声明。"""
        assert catalog._visible_for({"roles": ["master"]}, "workflow") is True
        assert catalog._visible_for({"roles": ["workflow"]}, "workflow") is True
        assert catalog._visible_for({"roles": ["worker"]}, "workflow") is False


class TestBuiltinMetadata:
    def test_builtin_descriptions_within_agent_skill_spec(self):
        """内置技能 description 必须满足 Agent Skill 规范：1–1024 字符。"""
        for skill in catalog.list_all_skills():
            if skill["source"] != "builtin":
                continue
            description = skill["description"]
            assert description.strip(), f"{skill['id']} 的 description 为空"
            assert len(description) <= 1024, f"{skill['id']} 的 description 超过 1024 字符"

class TestManagementApi:
    def test_list_all_skills_ignores_role_filter(self, roots):
        builtin, workspace = roots
        _write_skill(builtin, "excel")
        _write_skill(workspace, "worker-only", roles="[worker]",
                     extra="interfaces: [qq]\n")

        entries = {s["id"]: s for s in catalog.list_all_skills("test")}
        assert set(entries) == {"excel", "worker-only"}
        assert entries["worker-only"]["roles"] == ["worker"]
        assert entries["worker-only"]["interfaces"] == ["qq"]
        assert entries["excel"]["source"] == "builtin"
        assert entries["worker-only"]["source"] == "workspace"

    def test_get_skill_ignores_role_filter(self, roots):
        _, workspace = roots
        skill_dir = _write_skill(workspace, "worker-only", roles="[worker]")
        entry = catalog.get_skill("worker-only", "test")
        assert entry is not None
        assert entry["dir"] == str(skill_dir)
        assert entry["meta"]["roles"] == ["worker"]

    def test_list_skill_files(self, roots):
        _, workspace = roots
        skill_dir = _write_skill(workspace, "demo")
        (skill_dir / "references").mkdir()
        (skill_dir / "references" / "notes.md").write_text("x", encoding="utf-8")

        files = catalog.list_skill_files(str(skill_dir))
        assert files == ["references/notes.md", "skill.md"]


class TestFrontmatter:
    def test_folded_block_scalar(self):
        content = (
            "---\nname: Demo\ndescription: >\n  line one\n  line two\n---\nBody"
        )
        meta = catalog._parse_skill_frontmatter(content)
        assert meta["description"] == "line one line two"

    def test_literal_block_scalar(self):
        content = (
            "---\nname: Demo\ndescription: |\n  line one\n  line two\n---\nBody"
        )
        meta = catalog._parse_skill_frontmatter(content)
        assert meta["description"] == "line one\nline two"

    def test_indented_delimiter_inside_block_is_content(self):
        content = (
            "---\nname: Demo\ndescription: |\n  a\n  ---\n  b\n---\nBody"
        )
        meta = catalog._parse_skill_frontmatter(content)
        assert meta["description"] == "a\n---\nb"

    def test_yaml_list_block(self):
        content = (
            "---\nname: Demo\ndescription: d\nroles:\n  - master\n  - worker\n---\n"
        )
        meta = catalog._parse_skill_frontmatter(content)
        assert meta["roles"] == ["master", "worker"]

    def test_bom_and_crlf(self):
        content = "﻿---\r\nname: Demo\r\ndescription: d\r\n---\r\n"
        meta = catalog._parse_skill_frontmatter(content)
        assert meta["name"] == "Demo"
        assert meta["description"] == "d"

    def test_inline_comment_is_stripped(self):
        content = (
            "---\nname: Demo\ndescription: A test # note\n"
            "roles: [master, worker] # 角色\n---\n"
        )
        meta = catalog._parse_skill_frontmatter(content)
        assert meta["description"] == "A test"
        assert meta["roles"] == ["master", "worker"]

    def test_quoted_value_keeps_hash(self):
        content = '---\nname: Demo\ndescription: "a # b"\n---\n'
        meta = catalog._parse_skill_frontmatter(content)
        assert meta["description"] == "a # b"

    def test_indented_continuation_is_not_a_key(self):
        content = "---\nname: Demo\ndescription:\n  See https://example.com\n---\n"
        meta = catalog._parse_skill_frontmatter(content)
        assert meta["description"] == ""
        assert "See https" not in meta

    def test_unclosed_frontmatter_still_empty(self):
        assert catalog._parse_skill_frontmatter("---\nname: broken") == {}


class TestFingerprint:
    def test_fingerprint_changes_with_workspace_skills(self, roots):
        _, workspace = roots

        empty = catalog.workspace_skills_fingerprint("test")
        _write_skill(workspace, "one")
        after_add = catalog.workspace_skills_fingerprint("test")
        assert after_add != empty

        # 改内容（大小不同）后指纹变化
        (workspace / "one" / "skill.md").write_text(
            "---\nname: One\ndescription: changed and longer\n---\nbody",
            encoding="utf-8",
        )
        after_edit = catalog.workspace_skills_fingerprint("test")
        assert after_edit != after_add

        os.remove(workspace / "one" / "skill.md")
        after_remove = catalog.workspace_skills_fingerprint("test")
        assert after_remove == empty


class TestSkillToolWorkspace:
    def test_read_uses_workspace_dir(self, roots):
        _, workspace = roots
        skill_dir = _write_skill(workspace, "demo", body="body $SKILL_DIR")
        (skill_dir / "references").mkdir()
        (skill_dir / "references" / "sub.md").write_text("sub-content", encoding="utf-8")

        from core.tools.skill import SkillTool

        tool = SkillTool(role="master")
        result = tool.execute(action="read", skill_id="demo")
        assert not result.error
        assert str(skill_dir) in result.output
        assert str(skill_dir) in result.output.split("Base directory for this skill:")[1]
        assert "$SKILL_DIR" not in result.output

        sub = tool.execute(action="read", skill_id="demo", file="references/sub.md")
        assert not sub.error and "sub-content" in sub.output

    def test_list_marks_workspace_source(self, roots):
        builtin, workspace = roots
        _write_skill(builtin, "excel")
        _write_skill(workspace, "report")

        from core.tools.skill import SkillTool

        result = SkillTool(role="master").execute(action="list")
        assert "(workspace)" in result.output
        assert "(builtin)" in result.output

    def test_read_shadowed_builtin_returns_workspace_content(self, roots):
        builtin, workspace = roots
        _write_skill(builtin, "demo", body="builtin-body")
        _write_skill(workspace, "demo", body="workspace-body")

        from core.tools.skill import SkillTool

        result = SkillTool(role="master").execute(action="read", skill_id="demo")
        assert "workspace-body" in result.output
        assert "builtin-body" not in result.output


class TestSearch:
    def test_search_matches_name_and_ranks_it_higher(self, roots):
        builtin, _ = roots
        _write_skill(builtin, "courseware", name="课件生成", description="做课件、复习课件")
        _write_skill(builtin, "training-material", name="培训材料生成", description="培训材料与课件")

        hits = catalog.search_skills("master", "课件")
        # 名字命中排在前面；描述里提到课件的技能仍可见
        assert hits[0]["id"] == "courseware"
        assert {s["id"] for s in hits} == {"courseware", "training-material"}

    def test_search_splits_cjk_long_query(self, roots):
        builtin, _ = roots
        _write_skill(builtin, "courseware", name="课件生成", description="做课件")
        hits = catalog.search_skills("master", "帮我做个课件")
        assert [s["id"] for s in hits] == ["courseware"]

    def test_search_empty_and_no_match(self, roots):
        builtin, _ = roots
        _write_skill(builtin, "excel", name="Excel", description="表格")
        assert catalog.search_skills("master", " ") == []
        assert catalog.search_skills("master", "不存在xyz") == []


class TestPromptSection:
    def test_section_is_search_hint_not_list(self, roots, monkeypatch):
        builtin, workspace = roots
        _write_skill(builtin, "excel", name="Excel", description="表格")
        _write_skill(workspace, "report", name="周报", description="写周报")

        from core.prompt_sections import _build_skills_section

        section = _build_skills_section("master", None, "test")
        assert "2 skills are installed" in section
        assert "skill(action='search'" in section
        # 技能名 + id 常驻，描述不常驻
        assert "周报" in section and "(`report`)" in section
        assert "Excel" in section and "(`excel`)" in section
        assert "写周报" not in section

    def test_prompt_skill_cache_invalidates_on_install(self, roots, monkeypatch):
        _, workspace = roots

        from core.prompt_builder import _gen_skills

        class Runner:
            role = "master"
            workspace_uuid = "test"
            _turn_interface = None
            _mode = "interactive"

            def __init__(self):
                self._prompt_section_cache = {}

        runner = Runner()
        before = _gen_skills({}, runner)
        _write_skill(workspace, "new-skill", name="New Skill")
        after = _gen_skills({}, runner)

        assert before == ""
        assert "1 skills are installed" in after
