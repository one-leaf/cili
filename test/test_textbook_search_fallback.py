"""textbook_search 多词回退测试：整串无命中时按空格拆词检索并合并去重。

背景：把「函数零点 二分法」当整串匹配会 0 命中并回「教材里没有」，
实际上单词「二分法」命中多章——假否定会直接误导使用者。
"""

from __future__ import annotations


def _hit(cid: str, idx: int, title: str = "普通高中教科书·数学必修 第一册") -> dict:
    return {
        "cid": cid, "idx": idx, "title": title,
        "stage": "高中", "subject": "数学", "edition": "人教A版",
        "grade": "高一", "volume": "上册",
        "ch_title": "函数应用", "snip": "…二分法与求方程的近似解…",
    }


class _FakeStore:
    """按完整查询串返回预置命中，用来区分「整串」与「拆词」两条路径。"""

    def __init__(self, mapping: dict[str, list[dict]]):
        self.mapping = mapping
        self.calls: list[str] = []

    def search(self, query: str, **_kwargs) -> list[dict]:
        self.calls.append(query)
        return [dict(h) for h in self.mapping.get(query, [])]


def _tool(monkeypatch, mapping: dict[str, list[dict]]):
    from core.tools import textbook_search as mod

    store = _FakeStore(mapping)
    monkeypatch.setattr(mod.pack_store, "PackStore", lambda: store)
    return mod.TextbookSearchTool(), store


def test_multiword_falls_back_to_split_terms(monkeypatch):
    """整串 0 命中 → 拆词检索 → 合并去重，并在回执里说明。"""
    h1, h2 = _hit("cidA", 5), _hit("cidB", 3)
    tool, store = _tool(monkeypatch, {"函数零点": [h1], "二分法": [h1, h2]})

    result = tool.execute(query="函数零点 二分法", limit=10)

    assert not result.error
    assert "命中 2 条" in result.output          # h1 被去重，只剩 2 条
    assert "已按空格拆成" in result.output        # 明确告知走了拆词回退
    assert "函数零点" in store.calls and "二分法" in store.calls


def test_exact_hit_does_not_split(monkeypatch):
    """整串本身有命中时保持原行为，不额外拆词、不加说明。"""
    tool, store = _tool(monkeypatch, {"函数零点 二分法": [_hit("cidA", 5)]})

    result = tool.execute(query="函数零点 二分法", limit=10)

    assert not result.error
    assert "命中 1 条" in result.output
    assert "已按空格拆成" not in result.output
    assert store.calls == ["函数零点 二分法"]


def test_no_hit_anywhere_reports_missing(monkeypatch):
    """整串与拆词都无命中时仍是「没有包含」，不退化成空列表。"""
    tool, _store = _tool(monkeypatch, {})

    result = tool.execute(query="苹果 香蕉", limit=10)

    assert not result.error
    assert result.output.startswith("没有包含「苹果 香蕉」")


def test_single_word_query_unchanged(monkeypatch):
    """单词查询不走回退分支。"""
    tool, store = _tool(monkeypatch, {"二分法": [_hit("cidA", 8)]})

    result = tool.execute(query="二分法", limit=5)

    assert "命中 1 条" in result.output
    assert "已按空格拆成" not in result.output
    assert store.calls == ["二分法"]
