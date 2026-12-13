"""版本解析与比较原语（core.version）。"""

from __future__ import annotations

from core.version import (
    compare_versions,
    is_newer_version,
    parse_version,
    parse_version_prefix,
)


def test_parse_version_strips_suffix_per_segment():
    assert parse_version("1.2.3") == (1, 2, 3)
    assert parse_version("1.0.0-beta") == (1, 0, 0)
    assert parse_version("v2.0.0") == (2, 0, 0)
    assert parse_version("1..3") == (1, 0, 3)
    assert parse_version("abc") == (0,)


def test_parse_version_prefix_stops_at_first_non_numeric_segment():
    """依赖版本只比数字前缀：.post1 / rc1 不参与。"""
    assert parse_version_prefix("2.0.0.post1") == (2, 0, 0)
    assert parse_version_prefix("7.7.1rc1") == (7, 7, 1)
    assert parse_version_prefix("1.62.0") == (1, 62, 0)
    assert parse_version_prefix("") == ()


def test_compare_versions_pads_short_tuple():
    assert compare_versions("1.2.0", "1.2") == 0
    assert compare_versions("1.3", "1.2.9") == 1
    assert compare_versions("1.0.0", "1.0.1") == -1


def test_is_newer_version_date_format():
    assert is_newer_version("v20260912", "v20260911") is True
    assert is_newer_version("v20260912", "v20260912") is False
