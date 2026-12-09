"""思考档位解析：统一档位、按模型可用集就近收窄。"""

import pytest

from core.config import ResolvedModel
from core.llm.thinking import (
    DEFAULT_LEVELS_BY_PROTOCOL,
    THINKING_LEVELS,
    is_probe_request,
    is_valid_level,
    resolve_level,
    supported_levels,
    thinking_disabled,
)


def _model(**kw) -> ResolvedModel:
    kw.setdefault("name", "m")
    return ResolvedModel(**kw)


class TestSupportedLevels:
    def test_anthropic_default(self):
        assert supported_levels(_model(protocol="anthropic")) == ["off", "low", "medium", "high"]

    def test_openai_default_has_minimal(self):
        assert supported_levels(_model(protocol="openai")) == [
            "off", "minimal", "low", "medium", "high",
        ]

    def test_responses_default(self):
        assert supported_levels(_model(protocol="openai-responses")) == [
            "off", "low", "medium", "high",
        ]

    def test_unknown_protocol_falls_back_to_anthropic(self):
        assert supported_levels(_model(protocol="mystery")) == list(
            DEFAULT_LEVELS_BY_PROTOCOL["anthropic"]
        )

    def test_declared_levels_are_ordered(self):
        """显式声明按标准档位顺序输出，与配置顺序无关。"""
        model = _model(protocol="anthropic", thinking_levels=["max", "off", "low"])
        assert supported_levels(model) == ["off", "low", "max"]

    def test_declared_levels_filter_unknown_values(self):
        model = _model(protocol="anthropic", thinking_levels=["off", "bogus", "high"])
        assert supported_levels(model) == ["off", "high"]

    def test_chat_model_only_off(self):
        assert supported_levels(_model(model_type="chat", thinking_levels=["low", "high"])) == ["off"]


class TestResolveLevel:
    def test_returns_requested_when_supported(self):
        assert resolve_level(_model(), "medium") == "medium"

    def test_clamps_up_when_gap(self):
        """可用集缺 medium → 向上找 high。"""
        model = _model(thinking_levels=["off", "low", "high"])
        assert resolve_level(model, "medium") == "high"

    def test_clamps_down_when_no_higher(self):
        """请求 max 且不可用 → 向下找最近。"""
        model = _model(thinking_levels=["off", "low", "medium"])
        assert resolve_level(model, "max") == "medium"

    def test_minimal_maps_to_low_on_anthropic(self):
        """anthropic 缺省集没有 minimal → 向上到 low。"""
        assert resolve_level(_model(protocol="anthropic"), "minimal") == "low"

    def test_xhigh_clamps_to_high_by_default(self):
        assert resolve_level(_model(protocol="anthropic"), "xhigh") == "high"

    def test_unknown_requested_falls_back_to_medium(self):
        assert resolve_level(_model(), "bogus") == "medium"

    def test_none_falls_back_to_medium(self):
        assert resolve_level(_model(), None) == "medium"

    def test_chat_model_resolves_off(self):
        assert resolve_level(_model(model_type="chat"), "high") == "off"

    def test_custom_levels_enable_max(self):
        model = _model(thinking_levels=["off", "low", "high", "max"])
        assert resolve_level(model, "max") == "max"


class TestHelpers:
    def test_is_valid_level(self):
        assert all(is_valid_level(lv) for lv in THINKING_LEVELS)
        assert not is_valid_level("default")
        assert not is_valid_level("")

    def test_thinking_disabled(self):
        assert thinking_disabled(_model(), "off")
        assert thinking_disabled(_model(model_type="chat"), "high")
        assert not thinking_disabled(_model(), "low")

    def test_is_probe_request(self):
        """连接探测 / 标题生成这类极小 max_tokens 视为探测级。"""
        assert is_probe_request(10)
        assert is_probe_request(64)
        assert not is_probe_request(65)
        assert not is_probe_request(4096)
        assert not is_probe_request(None)
        assert not is_probe_request(0)
