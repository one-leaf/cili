"""培训材料技能测试：plan 校验、脑图渲染、质检规则。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "core" / "skills" / "training-material" / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render = _load("render_mindmap")
qa = _load("qa_training")


def _plan(**overrides):
    plan = {
        "schema_version": "1.0",
        "template": "business-v1",
        "meta": {
            "title": "供应链业务初始化",
            "root": {
                "name": "供应链业务初始化",
                "sub": "两大模块培训",
                "detail": {"scenario": "把历史业务数据初始化到新系统。", "steps": ["补录合同"]},
            },
            "scope_note": "数据基准：8 月结账后数据",
        },
        "branches": [
            {
                "id": "contract",
                "name": "合同初始化",
                "sub": "手工录入",
                "detail": {"scenario": "将历史合同补录至新系统。", "steps": ["补录完整合同"]},
                "leaves": [
                    {
                        "id": "contract-full",
                        "name": "完全未执行",
                        "sub": "补录完整合同→正常执行",
                        "detail": {"scenario": "合同已签订但未执行。", "flow": ["录入", "生效"]},
                    },
                    {
                        "id": "contract-partial",
                        "name": "部分执行",
                        "sub": "补录→人工控制下推",
                        "detail": {
                            "scenario": "合同已部分执行。",
                            "fields": ["合同号", "数量"],
                            "field_highlight": [1],
                            "rule": {"label": "编号规则", "formula": "HT + 0001", "examples": ["示例 HT0001"]},
                            "note": {"tone": "warning", "text": "**人工核对**剩余数量。"},
                        },
                    },
                ],
            }
        ],
    }
    plan.update(overrides)
    return plan


class TestRender:
    def test_render_minimal_plan(self):
        html = render.build_html(_plan())
        assert html.count('class="detail-page"') == 4  # 1 根 + 1 分支 + 2 叶子
        assert 'id="mapView"' in html
        assert "window.TRAINING_MAP" in html
        assert "http://" not in html and "https://" not in html
        assert "{{" not in html

    def test_detail_modules_rendered(self):
        html = render.build_html(_plan())
        assert '<div class="fields-grid">' in html
        assert '<div class="rule-box">' in html
        assert '<span class="flow-arrow">→</span>' in html
        assert 'note-box warning' in html
        assert "<strong>人工核对</strong>" in html

    def test_duplicate_id_rejected(self):
        plan = _plan()
        plan["branches"][0]["leaves"][1]["id"] = "contract-full"
        with pytest.raises(render.PlanError, match="id 重复"):
            render.validate(plan)

    def test_missing_scenario_rejected(self):
        plan = _plan()
        del plan["branches"][0]["leaves"][0]["detail"]["scenario"]
        with pytest.raises(render.PlanError, match="scenario"):
            render.validate(plan)

    def test_wrong_template_rejected(self):
        with pytest.raises(render.PlanError, match="template"):
            render.validate(_plan(template="parchment-v1"))

    def test_overlong_node_text_truncated(self):
        plan = _plan()
        plan["branches"][0]["name"] = "特别特别特别特别长的分支名称"
        svg = render.build_svg(plan)
        assert ">特别特别特别特别长的分支名称<" not in svg
        assert "特别特别特别特别长…" in svg

    def test_fit_text_keeps_short_text(self):
        assert render.fit_text("合同初始化", 200, 15) == "合同初始化"

    def test_page_without_note_has_no_reminder(self):
        html = render.build_html(_plan())
        assert "None" not in html
        assert html.count("重点提醒") == 1  # 只有带 note 的节点有提醒区

    def test_non_list_steps_rejected(self):
        plan = _plan()
        plan["branches"][0]["leaves"][0]["detail"]["steps"] = "先这样再那样"
        with pytest.raises(render.PlanError, match="steps"):
            render.validate(plan)

    def test_out_of_range_highlight_rejected(self):
        plan = _plan()
        plan["branches"][0]["leaves"][1]["detail"]["field_highlight"] = [5]
        with pytest.raises(render.PlanError, match="field_highlight"):
            render.validate(plan)


class TestQa:
    def test_valid_plan_passes(self):
        blockers, warnings = qa.check_plan(_plan())
        assert blockers == []

    def test_overlong_title_is_blocker(self):
        plan = _plan()
        plan["branches"][0]["leaves"][0]["name"] = "十几个汉字的叶子节点标题"
        blockers, _ = qa.check_plan(plan)
        assert any("标题超长" in b for b in blockers)

    def test_section_prefix_is_blocker(self):
        plan = _plan()
        plan["branches"][0]["sub"] = "10节·合同→订单→入库"
        blockers, _ = qa.check_plan(plan)
        assert any("节·" in b for b in blockers)

    def test_leaf_without_sub_is_warning(self):
        plan = _plan()
        del plan["branches"][0]["leaves"][0]["sub"]
        _, warnings = qa.check_plan(plan)
        assert any("副标题" in w for w in warnings)

    def test_too_many_branches_is_warning(self):
        plan = _plan()
        plan["branches"] = []
        for i in range(6):
            branch = {
                "id": f"b{i}",
                "name": f"模块{i}",
                "detail": {"scenario": "模块总览。"},
                "leaves": [{"id": f"b{i}l1", "name": "叶子", "sub": "一句话", "detail": {"scenario": "叶子。"}}],
            }
            plan["branches"].append(branch)
        _, warnings = qa.check_plan(plan)
        assert any("分支数" in w for w in warnings)

    def test_spaced_arrow_is_warning(self):
        plan = _plan()
        plan["branches"][0]["leaves"][0]["sub"] = "补录 → 正常执行"
        _, warnings = qa.check_plan(plan)
        assert any("箭头" in w for w in warnings)

    def test_external_resource_blocked(self):
        blockers, _, pages = qa.check_html(
            '<div id="mapView"></div><script src="https://cdn.example.com/a.js"></script>', 1024, None
        )
        assert any("外部" in b for b in blockers)
        assert pages == 0

    def test_detail_page_count_mismatch(self):
        plan = _plan()
        blockers, _, _ = qa.check_html('<div id="mapView"></div>window.TRAINING_MAP', 1024, plan)
        assert any("详情页数量不符" in b for b in blockers)


class TestSkillLayout:
    def test_skill_md_referenced_files_exist(self):
        skill_dir = SCRIPTS.parent
        text = (skill_dir / "skill.md").read_text(encoding="utf-8")
        for ref in (
            "scripts/render_mindmap.py",
            "scripts/qa_training.py",
            "references/training-plan.md",
            "references/course-design.md",
            "references/qa-checklist.md",
        ):
            assert (skill_dir / ref).is_file(), ref
            assert ref in text, ref

    def test_catalog_lists_training_material_for_master(self):
        from core import skills_catalog

        by_id = {s["id"]: s for s in skills_catalog.list_all_skills()}
        assert by_id["training-material"]["source"] == "builtin"
        assert by_id["training-material"]["roles"] == ["master", "worker"]
        assert "training-material" in {s["id"] for s in skills_catalog.list_skills("master")}
