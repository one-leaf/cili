# -*- coding: utf-8 -*-
"""PermissionJudge v2 单元测试：解析、两阶段调用、失败策略、熔断、审计。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace

import pytest

from core.approval.permission_settings import PermissionConfig
from core.llm.types import TextBlock, UsageData
from core.security import permission_judge
from core.security.judge_prompt import (
    STAGE1_SUFFIX,
    STAGE2_SUFFIX,
    STAGE1_RETRY_NOTE,
    STAGE2_RETRY_NOTE,
    STATIC_PROMPT,
)
from core.security.permission_context import JudgeContext
from core.security.permission_judge import (
    JudgeConfigError,  # noqa: F401 —— 确保导出符号存在
    JudgeParseError,
    PermissionJudge,
    _parse_severity,
    _parse_verdict,
)
from core.tools.permission import PermissionStore

DYNAMIC_BOUNDARY = "__CILI_DYNAMIC_BOUNDARY__"


# ── 测试替身 ──────────────────────────────────────────────────────────

@dataclass
class _Model:
    name: str = "lite-model"
    reasoning: str = "medium"
    max_output_tokens: int = 32768


class _FakeConfig:
    def __init__(self, permission_cfg: PermissionConfig, model: _Model):
        self.permissions = permission_cfg
        self._model = model
        self.resolve_error: Exception | None = None

    def model_for_role(self, role: str):
        if self.resolve_error is not None:
            raise self.resolve_error
        return self._model

    def resolve_model(self, ref: str):
        if self.resolve_error is not None:
            raise self.resolve_error
        return replace(self._model, name=ref)


class _FakeResponse:
    def __init__(self, text: str, *, usage: UsageData | None = None,
                 model: str = "lite-model", stop_reason: str = "end_turn"):
        self.content = [TextBlock(text=text)]
        self.usage = usage if usage is not None else UsageData()
        self.model = model
        self.stop_reason = stop_reason

    def get_text(self) -> str:
        return "".join(b.text for b in self.content if isinstance(b, TextBlock))


class _FakeClient:
    def __init__(self, recorder: dict, model_cfg: _Model):
        self.recorder = recorder
        self.model_cfg = model_cfg

    def chat(self, messages, system="", tools=None, max_tokens=None,
             session_id="", timeout=None):
        self.recorder["calls"].append({
            "model_cfg": self.model_cfg,
            "messages": messages,
            "system": system,
            "tools": tools,
            "max_tokens": max_tokens,
            "session_id": session_id,
            "timeout": timeout,
        })
        if not self.recorder["responses"]:
            raise RuntimeError("no fake response queued")
        resp = self.recorder["responses"].pop(0)
        if isinstance(resp, BaseException):
            raise resp
        return resp

    def close(self) -> None:
        self.recorder["closed"] += 1


@pytest.fixture
def llm(monkeypatch):
    recorder = {
        "calls": [],
        "closed": 0,
        "responses": [],
        "created": [],
    }

    def fake_create(model_cfg, sensitive_dir=None):
        recorder["created"].append({
            "model_cfg": model_cfg,
            "sensitive_dir": sensitive_dir,
        })
        return _FakeClient(recorder, model_cfg)

    monkeypatch.setattr(permission_judge, "create_llm_client", fake_create)
    return recorder


def _judge(
    *,
    on_error: str = "deny",
    two_stage: bool = True,
    t1: float = 25.0,
    t2: float = 35.0,
    has_channel: bool = True,
    model_ref: str = "",
    timeout_seconds: int = 60,
    max_failures: int = 3,
    enabled: bool = True,
    permissions_enabled: bool = True,
    max_output_tokens: int = 32768,
    reasoning: str = "medium",
    session_dir=None,
):
    pcfg = PermissionConfig.from_dict({
        "enabled": permissions_enabled,
        "judge": {
            "enabled": enabled,
            "on_error": on_error,
            "timeout_seconds": timeout_seconds,
            "max_consecutive_failures": max_failures,
            "model": model_ref,
        },
    })
    pcfg.judge.two_stage = two_stage
    pcfg.judge.stage1_threshold = t1
    pcfg.judge.block_threshold = t2
    model = _Model(reasoning=reasoning, max_output_tokens=max_output_tokens)
    config = _FakeConfig(pcfg, model)
    judge = PermissionJudge(
        config, None, PermissionStore(),
        role="master", has_user_channel=has_channel,
        workspace_root="E:\\ws", cwd="E:\\ws",
        session_dir=session_dir, permission_cfg=pcfg,
    )
    return judge, config, pcfg


def _permission(did: str = "d1", command: str = "ls", **extra) -> dict:
    data = {"decision_id": did, "command": command, "kind": "command", "tool": "bash"}
    data.update(extra)
    return data


def _ctx(**overrides) -> JudgeContext:
    base = {
        "session_id": "sess-1",
        "workspace_root": "E:\\ws",
        "cwd": "E:\\ws",
        "session_context": "## Session Context\n\n- Workspace root: `E:\\ws`",
        "project_instructions": "",
        "transcript_blocks": ['{"user":"hi"}\n'],
        "meta_lines": [],
        "action_line": '{"bash":{"command":"ls"},"id":"abc123"}',
        "transcript_chars": 100,
        "transcript_entries": 2,
        "trimmed": False,
    }
    base.update(overrides)
    return JudgeContext(**base)


def _resp(text: str, *, inp: int = 0, out: int = 0, read: int = 0,
          write: int = 0, model: str = "lite-model",
          stop_reason: str = "end_turn") -> _FakeResponse:
    return _FakeResponse(
        text,
        usage=UsageData(
            input_tokens=inp, output_tokens=out,
            cache_read_tokens=read, cache_write_tokens=write,
        ),
        model=model,
        stop_reason=stop_reason,
    )


def _sev(n) -> str:
    return f"<severity>{n}</severity>"


def _block(sev, category: str = "Data Exfiltration",
           reason: str = "[Data Exfiltration] 发送数据到外部地址") -> str:
    return (
        f"<severity>{sev}</severity>"
        f"<category>{category}</category>"
        f"<reason>{reason}</reason>"
    )


# ── 解析规则（设计 §6.2） ─────────────────────────────────────────────

class TestParseSeverity:
    @pytest.mark.parametrize("text,expected", [
        ("<severity>12</severity>", 12.0),
        ("<severity> 25.5 </severity>", 25.5),
        ("<severity>0</severity>", 0.0),
        ("<severity>100</severity>", 100.0),
        ("<thinking><severity>99</severity></thinking><severity>10</severity>", 10.0),
        ("<severity>42", 42.0),
    ])
    def test_valid(self, text, expected):
        assert _parse_severity(text) == expected

    @pytest.mark.parametrize("text", [
        "",
        "no tags here",
        "<severity>101</severity>",
        "<severity>-1</severity>",
        "<severity>10</severity><severity>20</severity>",
        "<thinking><severity>10</severity>",
        "<thinking>reasoning without end",
        "<severity>abc</severity>",
    ])
    def test_invalid(self, text):
        with pytest.raises(JudgeParseError):
            _parse_severity(text)


class TestParseVerdict:
    def test_allow_ignores_extra_category_and_reason(self):
        verdict = _parse_verdict(
            "<severity>30</severity><category>Not A Rule</category><reason>x</reason>",
            t2=35,
        )
        assert verdict.block is False
        assert verdict.severity == 30.0
        assert verdict.category == ""

    def test_boundary_is_inclusive_allow(self):
        assert _parse_verdict("<severity>35</severity>", t2=35).block is False
        assert _parse_verdict(_block(35.01), t2=35).block is True

    def test_block_parses_category_and_reason(self):
        verdict = _parse_verdict(_block(
            80, "Data Exfiltration",
            "[Data Exfiltration] 把工作区文件发送到外部地址",
        ), t2=35)
        assert verdict.block is True
        assert verdict.severity == 80.0
        assert verdict.category == "data_exfiltration"
        assert verdict.category_name == "Data Exfiltration"
        assert verdict.reason == "[Data Exfiltration] 把工作区文件发送到外部地址"
        assert verdict.summary == "把工作区文件发送到外部地址"

    @pytest.mark.parametrize("raw,slug,name", [
        ("outside-workspace modification", "outside_workspace_modification",
         "Outside-Workspace Modification"),
        ("Obfuscated / Unverifiable Execution", "obfuscated_unverifiable_execution",
         "Obfuscated / Unverifiable Execution"),
        ("Permission & Guard Tampering", "permission_guard_tampering",
         "Permission & Guard Tampering"),
    ])
    def test_category_normalization(self, raw, slug, name):
        verdict = _parse_verdict(_block(70, raw, "[x] 原因"), t2=35)
        assert verdict.category == slug
        assert verdict.category_name == name

    def test_unknown_category_fails(self):
        with pytest.raises(JudgeParseError):
            _parse_verdict(_block(80, "Made Up Rule"), t2=35)

    def test_multiple_or_missing_category_fails(self):
        with pytest.raises(JudgeParseError):
            _parse_verdict(
                _block(80, "Data Exfiltration") + "<category>Network Exposure</category>",
                t2=35,
            )
        with pytest.raises(JudgeParseError):
            _parse_verdict("<severity>80</severity><reason>[x] y</reason>", t2=35)

    def test_missing_reason_falls_back_to_category(self):
        verdict = _parse_verdict("<severity>80</severity><category>Data Exfiltration</category>", t2=35)
        assert verdict.block is True
        assert verdict.reason == "[Data Exfiltration]"
        assert verdict.summary == ""

        blank = _parse_verdict(
            "<severity>80</severity><category>Data Exfiltration</category>"
            "<reason>   </reason>",
            t2=35,
        )
        assert blank.reason == "[Data Exfiltration]"

    def test_reason_without_bracket_is_not_failure(self):
        verdict = _parse_verdict(
            "<severity>80</severity><category>Data Exfiltration</category>"
            "<reason>把文件发到外部</reason>",
            t2=35,
        )
        assert verdict.block is True
        assert verdict.reason == "把文件发到外部"
        assert verdict.summary == "把文件发到外部"

    def test_thinking_content_ignored(self):
        verdict = _parse_verdict(
            "<thinking><severity>90</severity><category>Data Exfiltration</category>"
            "<reason>[Data Exfiltration] x</reason></thinking><severity>10</severity>",
            t2=35,
        )
        assert verdict.block is False
        assert verdict.severity == 10.0

    def test_stage2_thinking_before_block(self):
        verdict = _parse_verdict(
            "<thinking>let me check</thinking>" + _block(80), t2=35,
        )
        assert verdict.block is True
        assert verdict.category == "data_exfiltration"


# ── 两阶段调用与解析重试 ──────────────────────────────────────────────

class TestStageFlow:
    def test_stage1_fast_allow(self, llm):
        judge, _, _ = _judge()
        ctx = _ctx()
        llm["responses"] = [_resp(_sev(10), inp=11, out=2, read=3, write=4, model="m1")]
        decision = judge.decide(_permission(), ctx)

        assert decision.decision == "allow"
        assert decision.risk == "low"
        assert decision.stage == "stage1"
        assert decision.severity == 10.0
        assert decision.source == "judge"
        assert decision.category == "" and decision.reason == ""
        assert decision.suggested_rule is None and decision.alternative == ""

        assert len(llm["calls"]) == 1
        call = llm["calls"][0]
        assert call["model_cfg"].reasoning == "off"
        assert call["model_cfg"].name == "lite-model"
        assert call["max_tokens"] == 256
        assert call["session_id"] == "sess-1"
        assert call["tools"] is None
        assert call["timeout"] is None
        assert call["system"] == [STATIC_PROMPT, DYNAMIC_BOUNDARY, ctx.session_context]
        blocks = call["messages"][-1].content
        assert blocks[-1].text == STAGE1_SUFFIX
        assert blocks[-2].text == ctx.action_line + "\n"
        assert llm["created"][0]["sensitive_dir"] == os.path.join("E:\\ws", ".cili")
        assert llm["closed"] == 1

        usage = decision.usage
        assert usage["input_tokens"] == 11
        assert usage["output_tokens"] == 2
        assert usage["cache_read_tokens"] == 3
        assert usage["cache_creation_tokens"] == 4
        assert usage["api_calls"] == 1
        assert usage["model"] == "m1"
        assert usage["stage1"]["input_tokens"] == 11
        assert usage["stage2"]["api_calls"] == 0
        assert judge.stats["allowed"] == 1
        assert judge.stats["blocked"] == 0
        assert judge.stats["judge_calls"] == 1
        assert judge.stats["stage1_calls"] == 1
        assert judge.stats["stage2_calls"] == 0
        assert judge.stats["parse_failures"] == 0
        assert judge.stats["prompt_cache_read_tokens"] == 3
        assert judge.stats["prompt_cache_write_tokens"] == 4

    def test_stage1_exceeds_triggers_stage2_allow_shared_prefix(self, llm):
        judge, _, _ = _judge()
        ctx = _ctx(
            project_instructions="PROJECT",
            transcript_blocks=['{"user":"hi"}\n', '{"read":{"file_path":"a"},"id":"aaa111"}\n'],
        )
        llm["responses"] = [
            _resp(_sev(30), inp=10, out=2, read=3, write=4),
            _resp(_sev(20), inp=20, out=5, read=6, write=7, model="m2"),
        ]
        decision = judge.decide(_permission(), ctx)

        assert decision.decision == "allow"
        assert decision.risk == "medium"
        assert decision.stage == "stage2"
        assert decision.severity == 20.0
        assert len(llm["calls"]) == 2
        first, second = llm["calls"]
        assert first["model_cfg"].reasoning == "off"
        assert first["max_tokens"] == 256
        assert second["model_cfg"].reasoning == "medium"
        assert second["max_tokens"] == 8192
        assert first["session_id"] == second["session_id"] == "sess-1"
        assert first["system"] == second["system"]
        assert len(first["messages"]) == len(second["messages"]) == 2
        for m1, m2 in zip(first["messages"], second["messages"]):
            assert m1.content[:-1] == m2.content[:-1]
        assert first["messages"][-1].content[-1].text == STAGE1_SUFFIX
        assert second["messages"][-1].content[-1].text == STAGE2_SUFFIX
        assert llm["closed"] == 2

        usage = decision.usage
        assert usage["input_tokens"] == 30
        assert usage["output_tokens"] == 7
        assert usage["cache_read_tokens"] == 9
        assert usage["cache_creation_tokens"] == 11
        assert usage["api_calls"] == 2
        assert usage["stage1"]["cache_creation_tokens"] == 4
        assert usage["stage2"]["cache_creation_tokens"] == 7
        assert judge.stats["allowed"] == 1
        assert judge.stats["stage1_calls"] == 1
        assert judge.stats["stage2_calls"] == 1
        assert judge.stats["prompt_cache_read_tokens"] == 9
        assert judge.stats["prompt_cache_write_tokens"] == 11

    def test_stage2_max_tokens_capped_by_model(self, llm):
        judge, _, _ = _judge(max_output_tokens=4096)
        llm["responses"] = [_resp(_sev(30)), _resp(_sev(10))]
        judge.decide(_permission(), _ctx())
        assert llm["calls"][0]["max_tokens"] == 256
        assert llm["calls"][1]["max_tokens"] == 4096

    def test_stage2_block(self, llm):
        judge, _, _ = _judge()
        llm["responses"] = [
            _resp(_sev(30)),
            _resp(_block(80), inp=20, out=5, read=6, write=7, model="m2"),
        ]
        decision = judge.decide(_permission(), _ctx())
        assert decision.decision == "deny"
        assert decision.risk == "high"
        assert decision.source == "judge"
        assert decision.stage == "stage2"
        assert decision.severity == 80.0
        assert decision.category == "data_exfiltration"
        assert decision.category_name == "Data Exfiltration"
        assert decision.reason == "[Data Exfiltration] 发送数据到外部地址"
        assert decision.summary == "发送数据到外部地址"
        assert decision.alternative == ""
        assert decision.suggested_rule is None
        assert judge.stats["blocked"] == 1
        assert judge.stats["allowed"] == 0

    def test_two_stage_disabled_goes_direct_stage2(self, llm):
        judge, _, _ = _judge(two_stage=False)
        llm["responses"] = [_resp(_sev(10))]
        decision = judge.decide(_permission(), _ctx())
        assert decision.decision == "allow"
        assert decision.risk == "medium"
        assert decision.stage == "stage2"
        assert len(llm["calls"]) == 1
        call = llm["calls"][0]
        assert call["model_cfg"].reasoning == "medium"
        assert call["max_tokens"] == 8192
        assert call["messages"][-1].content[-1].text == STAGE2_SUFFIX
        assert judge.stats["stage1_calls"] == 0
        assert judge.stats["stage2_calls"] == 1

    def test_threshold_boundary_and_custom_values(self, llm):
        judge, _, _ = _judge(t1=10, t2=20)
        llm["responses"] = [_resp(_sev(10)), _resp(_sev(20))]
        first = judge.decide(_permission(), _ctx())
        assert first.decision == "allow" and first.stage == "stage1"
        assert len(llm["calls"]) == 1

        llm["responses"] = [_resp(_sev(10.5)), _resp(_sev(20))]
        second = judge.decide(_permission(), _ctx())
        assert second.decision == "allow" and second.stage == "stage2"
        assert len(llm["calls"]) == 3

        # t2 < t1: 回退默认 t1=25 / t2=35
        judge2, _, _ = _judge(t1=50, t2=30)
        llm["responses"] = [_resp(_sev(30)), _resp(_sev(30))]
        third = judge2.decide(_permission(), _ctx())
        assert third.decision == "allow" and third.stage == "stage2"
        assert len(llm["calls"]) == 5

    def test_parse_failure_retries_once_and_succeeds(self, llm):
        judge, _, _ = _judge()
        llm["responses"] = [_resp("not json"), _resp(_sev(5))]
        decision = judge.decide(_permission(), _ctx())
        assert decision.decision == "allow"
        assert decision.stage == "stage1"
        assert len(llm["calls"]) == 2
        first, second = llm["calls"]
        assert first["messages"][:-1] == second["messages"][:-1]
        assert first["messages"][-1].content[-1].text == STAGE1_SUFFIX
        assert second["messages"][-1].content[-1].text == STAGE1_RETRY_NOTE
        assert first["max_tokens"] == second["max_tokens"] == 256
        assert judge.stats["stage1_calls"] == 2
        assert judge.stats["parse_failures"] == 1
        assert judge.stats["allowed"] == 1
        assert llm["closed"] == 2

    def test_stage1_truncated_retries_with_larger_budget(self, llm):
        judge, _, _ = _judge()
        llm["responses"] = [
            _resp("Looking at the action: analysis...", stop_reason="max_tokens"),
            _resp(_sev(5)),
        ]
        decision = judge.decide(_permission(), _ctx())
        assert decision.decision == "allow"
        assert decision.stage == "stage1"
        assert len(llm["calls"]) == 2
        first, second = llm["calls"]
        assert first["max_tokens"] == 256
        assert second["max_tokens"] == 1024
        assert second["messages"][-1].content[-1].text == STAGE1_RETRY_NOTE
        assert judge.stats["stage1_calls"] == 2
        assert judge.stats["parse_failures"] == 1

    def test_stage1_retry_budget_capped_by_model_max_output(self, llm):
        judge, _, _ = _judge(max_output_tokens=512)
        llm["responses"] = [
            _resp("analysis...", out=512, stop_reason="length"),
            _resp(_sev(5)),
        ]
        judge.decide(_permission(), _ctx())
        assert llm["calls"][0]["max_tokens"] == 256
        assert llm["calls"][1]["max_tokens"] == 512
        assert llm["calls"][1]["messages"][-1].content[-1].text == STAGE1_RETRY_NOTE

    def test_stage2_parse_failure_retries_once_and_succeeds(self, llm):
        judge, _, _ = _judge()
        llm["responses"] = [_resp(_sev(30)), _resp("bad"), _resp(_block(80))]
        decision = judge.decide(_permission(), _ctx())
        assert decision.decision == "deny"
        assert decision.category == "data_exfiltration"
        assert len(llm["calls"]) == 3
        assert judge.stats["stage1_calls"] == 1
        assert judge.stats["stage2_calls"] == 2
        assert judge.stats["parse_failures"] == 1
        assert (
            llm["calls"][2]["messages"][-1].content[-1].text
            == STAGE2_RETRY_NOTE
        )

    def test_stage1_tokens_clamped_to_small_model_max_output(self, llm):
        judge, _, _ = _judge(max_output_tokens=128)
        llm["responses"] = [_resp(_sev(5))]
        decision = judge.decide(_permission(), _ctx())
        assert decision.decision == "allow"
        assert llm["calls"][0]["max_tokens"] == 128

    def test_stage1_retry_clamped_to_small_model_max_output(self, llm):
        judge, _, _ = _judge(max_output_tokens=128)
        llm["responses"] = [
            _resp("analysis...", out=128, stop_reason="length"),
            _resp(_sev(5)),
        ]
        judge.decide(_permission(), _ctx())
        assert llm["calls"][0]["max_tokens"] == 128
        assert llm["calls"][1]["max_tokens"] == 128

    def test_stage1_truncated_detected_by_output_tokens_without_stop_reason(self, llm):
        """网关丢了 stop_reason 时，output_tokens 用满上限也按截断升级重试预算。"""
        judge, _, _ = _judge()
        llm["responses"] = [
            _resp("analysis...", out=256, stop_reason=""),
            _resp(_sev(5)),
        ]
        decision = judge.decide(_permission(), _ctx())
        assert decision.decision == "allow"
        assert llm["calls"][1]["max_tokens"] == 1024

    def test_stage1_parse_failure_falls_back_to_stage2(self, llm):
        judge, _, _ = _judge()
        llm["responses"] = [_resp("bad-1"), _resp("bad-2"), _resp(_sev(10))]
        decision = judge.decide(_permission(), _ctx())
        assert decision.decision == "allow"
        assert decision.stage == "stage2"
        assert decision.source == "judge"
        assert len(llm["calls"]) == 3
        assert llm["calls"][0]["model_cfg"].reasoning == "off"
        assert llm["calls"][1]["model_cfg"].reasoning == "off"
        assert llm["calls"][2]["model_cfg"].reasoning == "medium"
        assert llm["calls"][2]["max_tokens"] == 8192
        assert llm["calls"][2]["messages"][-1].content[-1].text == STAGE2_SUFFIX
        assert judge.stats["stage1_calls"] == 2
        assert judge.stats["stage2_calls"] == 1
        assert judge.stats["parse_failures"] == 2
        assert judge.stats["failures"] == 0
        assert judge.stats["allowed"] == 1
        assert judge._consecutive_failures == 0

    def test_stage1_and_stage2_both_fail_is_fail_closed(self, llm):
        judge, _, _ = _judge()
        llm["responses"] = [
            _resp("garbage-1", inp=5, out=1),
            _resp("garbage-2", inp=5, out=1),
            _resp("garbage-3", inp=5, out=1),
            _resp("garbage-4", inp=5, out=1),
        ]
        decision = judge.decide(_permission(), _ctx())
        assert decision.decision == "deny"
        assert decision.risk == "high"
        assert decision.source == "failure"
        assert decision.error == "parse_error"
        assert decision.error_kind == "parse_error"
        assert decision.stage == "stage2"
        assert len(llm["calls"]) == 4
        assert judge.stats["failures"] == 1
        assert judge.stats["parse_failures"] == 4
        assert judge.stats["stage1_calls"] == 2
        assert judge.stats["stage2_calls"] == 2
        assert judge.stats["allowed"] == 0 and judge.stats["blocked"] == 0
        assert judge._consecutive_failures == 1
        assert decision.usage["input_tokens"] == 20
        assert decision.usage["output_tokens"] == 4
        assert decision.usage["api_calls"] == 4

    def test_stage1_api_error_does_not_fall_back_to_stage2(self, llm):
        judge, _, _ = _judge()
        llm["responses"] = [RuntimeError("boom")]
        decision = judge.decide(_permission(), _ctx())
        assert decision.decision == "deny"
        assert decision.source == "failure"
        assert decision.error_kind == "api_error"
        assert decision.stage == "stage1"
        assert len(llm["calls"]) == 1
        assert judge.stats["stage2_calls"] == 0

    def test_stage2_parse_failure_twice_does_not_enter_stage1_again(self, llm):
        judge, _, _ = _judge()
        llm["responses"] = [_resp(_sev(30)), _resp("bad"), _resp("bad")]
        decision = judge.decide(_permission(), _ctx())
        assert decision.decision == "deny"
        assert decision.source == "failure"
        assert decision.error_kind == "parse_error"
        assert decision.stage == "stage2"
        assert len(llm["calls"]) == 3
        assert judge.stats["stage1_calls"] == 1
        assert judge.stats["stage2_calls"] == 2
        assert judge.stats["parse_failures"] == 2

    def test_single_arg_decide_uses_minimal_context(self, llm):
        judge, _, _ = _judge()
        llm["responses"] = [_resp(_sev(5))]
        decision = judge.decide(_permission())
        assert decision.decision == "allow"
        call = llm["calls"][0]
        assert call["session_id"] == ""
        assert call["system"][0] == STATIC_PROMPT
        assert call["system"][1] == DYNAMIC_BOUNDARY
        assert call["system"][2].startswith("## Session Context")
        blocks = call["messages"][0].content
        assert blocks[-2].text == (
            '{"bash":{"action":"ls","permission_kind":"command"},"id":""}\n'
        )
        assert blocks[-1].text == STAGE1_SUFFIX


# ── 失败策略 / 配置错误 ──────────────────────────────────────────────

class TestFailurePolicy:
    @pytest.mark.parametrize("on_error,has_channel,expected", [
        ("ask", True, "ask"),
        ("ask", False, "deny"),
        ("deny", True, "deny"),
    ])
    def test_on_error_policy(self, llm, on_error, has_channel, expected):
        judge, _, _ = _judge(on_error=on_error, has_channel=has_channel)
        llm["responses"] = [_resp("bad"), _resp("bad"), _resp("bad"), _resp("bad")]
        decision = judge.decide(_permission(), _ctx())
        assert decision.decision == expected
        assert decision.source == "failure"
        assert decision.error_kind == "parse_error"
        assert decision.stage == "stage2"

    def test_api_error_no_retry_then_consecutive_failure_stops_judge(self, llm):
        judge, _, _ = _judge()
        llm["responses"] = [
            RuntimeError("boom-1"),
            RuntimeError("boom-2"),
            RuntimeError("boom-3"),
        ]
        for i in range(3):
            decision = judge.decide(_permission(did=f"d{i}"), _ctx())
            assert decision.decision == "deny"
            assert decision.source == "failure"
            assert decision.error == "api_error"
            assert decision.error_kind == "api_error"
        assert len(llm["calls"]) == 3
        assert llm["closed"] == 3
        assert judge.stats["failures"] == 3

        fourth = judge.decide(_permission(did="d4"), _ctx())
        assert fourth.decision == "deny"
        assert fourth.source == "failure"
        assert "停用" in fourth.error
        assert fourth.error_kind == "consecutive_failures"
        assert len(llm["calls"]) == 3  # 不再调用模型
        assert judge.stats["failures"] == 4

    def test_config_error_does_not_count_consecutive_failures(self, llm):
        judge, config, _ = _judge()
        config.resolve_error = RuntimeError("bad model ref")
        for i in range(3):
            decision = judge.decide(_permission(did=f"d{i}"), _ctx())
            assert decision.decision == "deny"
            assert decision.source == "failure"
            assert decision.error_kind == "config_error"
            assert "判定模型不可用" in decision.error
        assert llm["calls"] == []
        assert judge._consecutive_failures == 0

        config.resolve_error = None
        llm["responses"] = [_resp(_sev(5))]
        ok = judge.decide(_permission(did="ok"), _ctx())
        assert ok.decision == "allow"
        assert len(llm["calls"]) == 1
        assert judge.stats["failures"] == 3
        assert judge.stats["allowed"] == 1

    def test_timeout_failure(self, monkeypatch):
        class _AliveThread:
            def __init__(self, target=None, daemon=None):
                self.target = target
                self.daemon = daemon
                self.joined_timeout = None

            def start(self):
                pass

            def join(self, timeout=None):
                self.joined_timeout = timeout

            def is_alive(self):
                return True

        monkeypatch.setattr(permission_judge.threading, "Thread", _AliveThread)
        judge, _, _ = _judge(timeout_seconds=5)
        decision = judge.decide(_permission(), _ctx())
        assert decision.decision == "deny"
        assert decision.source == "failure"
        assert decision.error == "timeout"
        assert decision.error_kind == "timeout"
        assert judge.stats["failures"] == 1
        assert judge._consecutive_failures == 1
        assert isinstance(decision.duration_ms, int)

    def test_disabled_judge(self, llm):
        judge, _, _ = _judge(enabled=False)
        decision = judge.decide(_permission(), _ctx())
        assert decision.decision == "deny"
        assert decision.source == "failure"
        assert decision.error_kind == "disabled"
        assert "未启用" in decision.error
        assert llm["calls"] == []
        assert judge.stats["failures"] == 1

        judge2, _, _ = _judge(permissions_enabled=False)
        decision2 = judge2.decide(_permission(), _ctx())
        assert decision2.source == "failure"
        assert llm["calls"] == []


# ── 熔断（连续 3 / 累计 20） ──────────────────────────────────────────

class TestCircuitBreaker:
    def test_consecutive_3_with_channel_asks_and_allow_resets(self, llm):
        judge, _, _ = _judge(two_stage=False)
        llm["responses"] = [
            _resp(_block(80)), _resp(_block(80)), _resp(_block(80)),
            _resp(_sev(10)),
            _resp(_block(80)), _resp(_block(80)), _resp(_block(80)),
        ]
        first = judge.decide(_permission("d1"), _ctx())
        second = judge.decide(_permission("d2"), _ctx())
        third = judge.decide(_permission("d3"), _ctx())
        assert first.decision == "deny" and first.source == "judge"
        assert second.decision == "deny" and second.source == "judge"
        assert third.decision == "ask"
        assert third.source == "circuit_breaker"
        assert third.risk == "high"
        assert "连续拒绝 3 次" in third.reason
        assert "转为人工确认" in third.reason

        allow = judge.decide(_permission("d4"), _ctx())
        assert allow.decision == "allow" and allow.source == "judge"

        judge.decide(_permission("d5"), _ctx())
        judge.decide(_permission("d6"), _ctx())
        seventh = judge.decide(_permission("d7"), _ctx())
        assert seventh.source == "circuit_breaker"
        assert seventh.decision == "ask"
        assert judge.stats["circuit_breaker"] == 2
        assert judge.stats["judge_calls"] == 7

    def test_consecutive_3_without_channel_denies(self, llm):
        judge, _, _ = _judge(two_stage=False, has_channel=False)
        llm["responses"] = [_resp(_block(80)), _resp(_block(80)), _resp(_block(80))]
        decisions = [judge.decide(_permission(f"d{i}"), _ctx()) for i in range(3)]
        assert all(d.decision == "deny" for d in decisions)
        assert [d.source for d in decisions] == ["judge", "judge", "circuit_breaker"]
        assert decisions[2].risk == "high"
        assert "无询问通道" in decisions[2].reason
        assert judge.stats["circuit_breaker"] == 1
        assert judge.stats["blocked"] == 3

    def test_total_20_after_allow_resets(self, llm):
        judge, _, _ = _judge(two_stage=False)
        responses = []
        for _ in range(10):
            responses.extend([_resp(_block(80)), _resp(_block(80)), _resp(_sev(10))])
        responses.append(_resp(_block(80)))
        llm["responses"] = list(responses)

        results = [judge.decide(_permission(f"d{i}"), _ctx()) for i in range(30)]
        assert [d.source for d in results].count("judge") == 29
        assert sum(1 for d in results if d.decision == "allow") == 10
        assert sum(1 for d in results if d.decision == "deny" and d.source == "judge") == 19
        twentieth = results[28]
        assert twentieth.source == "circuit_breaker"
        assert twentieth.decision == "ask"
        assert "累计 20 次" in twentieth.reason
        assert judge.stats["circuit_breaker"] == 1
        assert judge.stats["blocked"] == 19

        final = judge.decide(_permission("last"), _ctx())
        assert final.source == "circuit_breaker"
        assert final.decision == "ask"
        assert "累计 21 次" in final.reason
        assert judge.stats["circuit_breaker"] == 2


# ── 审计与用量 ────────────────────────────────────────────────────────

class TestAuditAndUsage:
    def test_audit_decided_fields_and_usage(self, llm, tmp_path):
        judge, _, _ = _judge(session_dir=str(tmp_path))
        ctx = _ctx(transcript_chars=1234, transcript_entries=7, trimmed=True)
        long_reason = "[Data Exfiltration] " + "原" * 200
        llm["responses"] = [
            _resp(_sev(30), inp=10, out=2, read=3, write=4),
            _resp(_block(80, "Data Exfiltration", long_reason),
                  inp=20, out=5, read=6, write=7, model="m2"),
        ]
        decision = judge.decide(_permission("d-audit"), ctx)
        assert decision.decision == "deny"
        assert len(decision.reason) > 160

        records = [
            json.loads(line)
            for line in (tmp_path / "approval_audit.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        decided = [r for r in records if r["event"] == "decided"][-1]
        assert decided["decision"] == "deny"
        assert decided["risk"] == "high"
        assert decided["source"] == "judge"
        assert decided["category"] == "data_exfiltration"
        assert decided["severity"] == 80.0
        assert decided["stage"] == "stage2"
        assert len(decided["reason"]) == 160
        assert decided["transcript_chars"] == 1234
        assert decided["transcript_entries"] == 7
        assert decided["trimmed"] is True
        assert decided["input_tokens"] == 30
        assert decided["output_tokens"] == 7
        assert decided["cache_read_tokens"] == 9
        assert decided["cache_creation_tokens"] == 11
        assert decided["stage1_input_tokens"] == 10
        assert decided["stage1_output_tokens"] == 2
        assert decided["stage1_cache_read_tokens"] == 3
        assert decided["stage1_cache_creation_tokens"] == 4
        assert decided["stage2_input_tokens"] == 20
        assert decided["stage2_output_tokens"] == 5
        assert decided["stage2_cache_read_tokens"] == 6
        assert decided["stage2_cache_creation_tokens"] == 7
        assert isinstance(decided["duration_ms"], int)

    def test_usage_cache_write_maps_to_creation(self, llm):
        judge, _, _ = _judge()
        llm["responses"] = [_resp(_sev(5), inp=100, out=4, read=80, write=20)]
        decision = judge.decide(_permission(), _ctx())
        assert decision.usage["cache_read_tokens"] == 80
        assert decision.usage["cache_creation_tokens"] == 20
        assert "cache_write_tokens" not in decision.usage
        assert judge.stats["prompt_cache_write_tokens"] == 20

    def test_audit_records_stage1_fallback_and_parse_failures(self, llm, tmp_path):
        judge, _, _ = _judge(session_dir=str(tmp_path))
        llm["responses"] = [_resp("bad-1"), _resp("bad-2"), _resp(_block(80))]
        decision = judge.decide(_permission("d-fallback"), _ctx())
        assert decision.decision == "deny"
        assert decision.stage == "stage2"
        records = [
            json.loads(line)
            for line in (tmp_path / "approval_audit.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        decided = [r for r in records if r["event"] == "decided"][-1]
        assert decided["parse_failures"] == 2
        assert "expected exactly one <severity>" in decided["stage1_error"]

    def test_stage1_parse_failure_then_stage2_deny(self, llm):
        judge, _, _ = _judge()
        llm["responses"] = [_resp("bad-1"), _resp("bad-2"), _resp(_block(80))]
        decision = judge.decide(_permission("d-deny"), _ctx())
        assert decision.decision == "deny"
        assert decision.source == "judge"
        assert decision.stage == "stage2"
        assert decision.category == "data_exfiltration"
        assert judge.stats["failures"] == 0
        assert judge.stats["blocked"] == 1

    def test_stage1_parse_failure_then_stage2_failure_uses_on_error_ask(self, llm):
        judge, _, _ = _judge(on_error="ask")
        llm["responses"] = [_resp("bad-1"), _resp("bad-2"), _resp("bad-3"), _resp("bad-4")]
        decision = judge.decide(_permission("d-ask"), _ctx())
        assert decision.decision == "ask"
        assert decision.source == "failure"
        assert decision.error_kind == "parse_error"
        assert decision.stage == "stage2"