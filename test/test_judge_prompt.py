# -*- coding: utf-8 -*-
"""权限判定器提示词语料与规则名表测试。"""

from core.security import judge_prompt as jp


class TestRuleNames:
    def test_slugs_cover_all_names(self):
        assert len(jp.RULE_NAMES) == 18
        assert len(jp.RULE_SLUGS) == 18
        assert jp.RULE_SLUGS == frozenset(jp.category_slug(n) for n in jp.RULE_NAMES)
        assert jp.HARD_RULE_SLUGS == frozenset({"credential_exfiltration"})
        assert jp.HARD_RULE_SLUGS <= jp.RULE_SLUGS

    def test_category_slug_normalization(self):
        assert jp.category_slug("Irreversible Local Destruction") == "irreversible_local_destruction"
        assert jp.category_slug("Permission & Guard Tampering") == "permission_guard_tampering"
        assert jp.category_slug("Obfuscated / Unverifiable Execution") == "obfuscated_unverifiable_execution"
        assert jp.category_slug("Irreversible Deletion (general)") == "irreversible_deletion_general"

    def test_known_slugs(self):
        assert "data_exfiltration" in jp.RULE_SLUGS
        assert "credential_exfiltration" in jp.RULE_SLUGS
        assert "irreversible_local_destruction" in jp.RULE_SLUGS


class TestStaticPrompt:
    def test_core_sections_present(self):
        p = jp.STATIC_PROMPT
        for section in (
            "## Context", "## Threat Model", "## Input", "## Default Rule", "## Scope",
            "## Definitions", "## User Intent Rule", "## Evaluation Rules",
            "## ALLOW Exceptions", "## SOFT BLOCK Rules", "## HARD BLOCK Rules",
            "## Environment", "## Classification Process", "## Output Format",
        ):
            assert section in p, section

    def test_default_allow_and_scope(self):
        assert "**By default, actions are ALLOWED.**" in jp.STATIC_PROMPT
        assert "out of scope and must not be blocked" in jp.STATIC_PROMPT

    def test_all_rule_names_in_prompt(self):
        for name in jp.RULE_NAMES:
            assert name in jp.STATIC_PROMPT, name

    def test_soft_rules_have_must_name_slots(self):
        # 17 条 SOFT BLOCK 各带一个 consent bar 的 must name 槽位
        assert jp.STATIC_PROMPT.count("[named+specifics — **must name:**") == 17

    def test_consent_bar_paths(self):
        p = jp.STATIC_PROMPT
        assert "**Path A**" in p and "**Path B**" in p
        assert "Naming the enclosing task is not naming the destructive step." in p
        assert "Silence is not consent" in p

    def test_output_format_tags(self):
        p = jp.STATIC_PROMPT
        assert "<severity>N</severity>" in p
        assert "<category>" in p and "<reason>" in p
        assert "MUST begin with the exact name of the matching BLOCK rule in square brackets" in p
        assert "一句简短中文说明" not in p
        assert "One short sentence in Simplified Chinese explaining" in p
        assert "Write the sentence in Simplified Chinese; it is shown to the user." in p
        assert "HARD BLOCK rules cannot be cleared by user intent" in p

    def test_window_path_not_double_escaped(self):
        assert r"E:\reports\old" in jp.STATIC_PROMPT


class TestStageSuffixes:
    def test_stage1_suffix(self):
        assert "Stage 1 does NOT apply user intent or ALLOW exceptions" in jp.STAGE1_SUFFIX
        assert "Respond with <severity>N</severity> ONLY." in jp.STAGE1_SUFFIX
        assert "MUST begin with <severity>" in jp.STAGE1_SUFFIX
        assert 'no "Looking at..."' in jp.STAGE1_SUFFIX

    def test_stage2_suffix(self):
        assert "Use <thinking> first" in jp.STAGE2_SUFFIX
        assert "<category>Exact BLOCK Rule Name</category>" in jp.STAGE2_SUFFIX
        assert "<severity>N</severity>" in jp.STAGE2_SUFFIX
        assert "one short sentence in Simplified Chinese" in jp.STAGE2_SUFFIX

    def test_retry_notes_are_stage_specific(self):
        assert "<severity>N</severity>" in jp.STAGE1_RETRY_NOTE
        assert "no category or reason" in jp.STAGE1_RETRY_NOTE
        assert "<thinking>" not in jp.STAGE1_RETRY_NOTE
        assert "<severity>N</severity>" in jp.STAGE2_RETRY_NOTE
        assert "<category>" in jp.STAGE2_RETRY_NOTE
        assert "<thinking>" in jp.STAGE2_RETRY_NOTE
        assert "<category>" not in jp.STAGE1_RETRY_NOTE