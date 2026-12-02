"""正文引用审计测试：缺失/孤儿/歧义、未引用断言、claim 包。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

SCRIPTS = (
    Path(__file__).resolve().parents[1]
    / "core" / "skills" / "citation-check" / "scripts"
)
sys.path.insert(0, str(SCRIPTS))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


audit = _load("manuscript_audit")

REFS = """
@article{smith2020,
  title = {Paper A},
  author = {Smith, John},
  year = {2020}
}
@article{lee2021,
  title = {Paper B},
  author = {Lee, Ann},
  year = {2021}
}
@article{brown2022,
  title = {Paper C},
  author = {Brown, Bob},
  year = {2022}
}
"""

MANUSCRIPT = """
# Draft

Smith (2020) showed that X improves Y. Lee (2021) found a 42% improvement.
This sentence has no citation and shows a 30% gain. [1] supports Z.
Doe (2019) claimed W. 张三（2020）报告了结果。
"""


def _write(tmp_path: Path):
    refs = tmp_path / "refs.bib"
    refs.write_text(REFS, encoding="utf-8")
    draft = tmp_path / "draft.md"
    draft.write_text(MANUSCRIPT, encoding="utf-8")
    return draft, refs


def test_extract_citations_modes():
    sentence = "Smith (2020) and Lee (2021) showed [1-2]."
    citations = audit.extract_citations(sentence)
    kinds = {(c["kind"], c.get("name"), c.get("year"), tuple(c.get("numbers") or []))
             for c in citations}
    assert ("author-year", "smith", 2020, ()) in kinds
    assert ("author-year", "lee", 2021, ()) in kinds
    assert ("numeric", None, None, (1, 2)) in kinds


def test_numeric_range_expands():
    citations = audit.extract_citations("See [1-3].")
    assert citations[0]["numbers"] == [1, 2, 3]


def test_main_reports_missing_orphan_uncited_and_claims(tmp_path):
    draft, refs = _write(tmp_path)
    out_md = tmp_path / "review" / "audit.md"
    out_json = tmp_path / "review" / "audit.json"
    claims = tmp_path / "review" / "claims.json"
    code = audit.main([
        "--manuscript", str(draft), "--refs", str(refs),
        "--out-md", str(out_md), "--out-json", str(out_json),
        "--claims-out", str(claims),
    ])
    assert code == 0
    report = out_md.read_text(encoding="utf-8")
    assert "## 缺失引用" in report
    assert "Doe (2019)" in report
    assert "## 未被正文引用的条目" in report
    assert "Paper C" in report
    assert "## 疑似未引用断言" in report
    assert "30% gain" in report
    assert "## Claim 审计包" in report
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["missing"]
    assert any(ref["key"] == "brown2022" for ref in payload["orphans"])
    assert payload["uncited_assertions"]
    assert payload["claims"]
    packet = json.loads(claims.read_text(encoding="utf-8"))
    assert packet and all("sentence" in claim for claim in packet)


def test_chinese_author_year_is_extracted():
    citations = audit.extract_citations("张三（2020）报告了结果。")
    assert citations
    assert citations[0]["name"] == "张三"
    assert citations[0]["year"] == 2020