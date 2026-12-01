# -*- coding: utf-8 -*-
"""chunk_markdown 契约：每片必须 ≤ limit（含跨片围栏补丁）。"""

import pytest

from core.text_chunk import chunk_markdown


def _fenced_text(n: int = 200) -> str:
    return "```python\n" + "\n".join(f"print({i})" for i in range(n)) + "\n```"


@pytest.mark.parametrize("limit", [60, 100, 1800])
def test_every_chunk_within_limit_with_fences(limit):
    chunks = chunk_markdown(_fenced_text(), limit)
    assert chunks
    assert max(len(c) for c in chunks) <= limit


def test_plain_text_within_limit():
    text = "\n".join("x" * 40 for _ in range(50))
    chunks = chunk_markdown(text, 100)
    assert max(len(c) for c in chunks) <= 100


def test_short_text_unchanged():
    assert chunk_markdown("hello", 10) == ["hello"]
    assert chunk_markdown("", 10) == []
