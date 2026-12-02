"""引用核查技能测试：解析、匹配、状态与报告生成（不联网）。"""

from __future__ import annotations

import importlib.util
import json
import urllib.error
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "core" / "skills" / "citation-check" / "scripts" / "citation_check.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("citation_check", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cc = _load()

EMPTY_FEED = b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>'


def _item(**overrides):
    item = {"title": "", "doi": "", "authors": [], "year": None, "venue": "", "raw": ""}
    item.update(overrides)
    return item


def _crossref_payload(**overrides):
    message = {
        "DOI": "10.5555/attention",
        "title": ["Attention Is All You Need"],
        "author": [{"family": "Vaswani", "given": "Ashish"}],
        "issued": {"date-parts": [[2017]]},
        "container-title": ["NeurIPS"],
    }
    message.update(overrides)
    return {"message": message}


def _empty(url, timeout, headers):
    """所有来源都返回“无结果”。"""
    if "api.crossref.org" in url:
        return b'{"message": {"items": []}}'
    if "api.openalex.org" in url:
        return b'{"results": []}'
    if "export.arxiv.org" in url:
        return EMPTY_FEED
    if "eutils.ncbi.nlm.nih.gov" in url:
        return b'{"esearchresult": {"idlist": []}}'
    raise AssertionError(f"unexpected URL: {url}")


class TestParsing:
    def test_parse_bibtex_fields(self):
        text = """
@article{vaswani2017,
  title = {Attention Is All You Need},
  author = {Vaswani, Ashish and Shazeer, Noam},
  year = {2017},
  doi = {https://doi.org/10.5555/3295222.3295349},
  journal = {NeurIPS}
}
@book{knuth1997,
  title = {The Art of Computer Programming},
  author = {Knuth, Donald E.},
  year = 1997,
  publisher = {Addison-Wesley}
}
"""
        items = cc.parse_bibtex(text)
        assert len(items) == 2
        first = items[0]
        assert first["title"] == "Attention Is All You Need"
        assert first["doi"] == "10.5555/3295222.3295349"
        assert first["authors"] == ["Vaswani, Ashish", "Shazeer, Noam"]
        assert first["year"] == 2017
        assert first["venue"] == "NeurIPS"
        assert items[1]["venue"] == "Addison-Wesley"

    def test_parse_csv_headers_case_insensitive(self):
        text = (
            "TITLE,AUTHORS,YEAR,DOI,VENUE\n"
            'Attention Is All You Need,"Vaswani, Ashish",2017,10.5555/x,NeurIPS\n'
        )
        items = cc.parse_csv(text)
        assert len(items) == 1
        assert items[0]["title"] == "Attention Is All You Need"
        assert items[0]["authors"] == ["Vaswani, Ashish"]
        assert items[0]["year"] == 2017
        assert items[0]["doi"] == "10.5555/x"
        assert items[0]["venue"] == "NeurIPS"

    def test_parse_csv_quoted_newline(self):
        """CSV 引号字段可以跨行；不能按 splitlines 粗暴切。"""
        text = (
            "title,authors,year,doi\n"
            '"A title\nwith a newline","Smith, J",2020,10.1000/x\n'
        )
        items = cc.parse_csv(text)
        assert len(items) == 1
        assert items[0]["title"] == "A title with a newline"
        assert items[0]["doi"] == "10.1000/x"

    def test_parse_lines_prefers_doi_over_title(self):
        items = cc.parse_lines(
            "- Smith, J. (2020). A paper. https://doi.org/10.1000/ABC.\n"
            "Another title line\n"
        )
        assert items[0]["doi"] == "10.1000/abc"
        assert items[0]["title"] == "Smith, J. (2020). A paper"
        assert items[1]["title"] == "Another title line"

    def test_full_reference_line_keeps_title(self):
        items = cc.parse_lines(
            "- Vaswani, A., et al. (2017). Attention is all you need. NeurIPS, 30, 5998-6008.\n"
        )
        assert items[0]["title"].startswith("Vaswani")
        assert items[0]["year"] == 2017

    def test_parse_input_gbk_fallback(self, tmp_path):
        path = tmp_path / "refs.md"
        path.write_bytes("- 张三. (2020). 中文标题. 示例学报.\n".encode("gb18030"))
        items = cc.parse_input(path)
        assert "中文标题" in items[0]["title"]

    def test_clean_text_strips_named_tags_only(self):
        assert cc.normalize_title("CO<sub>2</sub> emissions") == cc.normalize_title("CO2 emissions")
        assert cc._clean_text("p < 0.05 > baseline") == "p < 0.05 > baseline"

    def test_parse_online_bib_entry(self):
        """@online / @report 等常见条目也要能解析。"""
        items = cc.parse_bibtex(
            "@online{who2024,\n"
            "  title = {World Health Report},\n"
            "  author = {World Health Organization},\n"
            "  year = {2024},\n"
            "  url = {https://example.org/report}\n"
            "}\n"
        )
        assert len(items) == 1
        assert items[0]["title"] == "World Health Report"
        assert items[0]["year"] == 2024

    def test_pubmed_record_extracts_doi_from_value(self):
        record = cc._pubmed_record({
            "title": "PubMed Paper",
            "uid": "123",
            "pubdate": "2020",
            "articleids": [{"idtype": "doi", "value": "https://doi.org/10.5555/PM"}],
            "authors": [{"name": "Smith J"}],
        })
        assert record["doi"] == "10.5555/pm"
        assert record["url"] == "https://pubmed.ncbi.nlm.nih.gov/123/"


class TestDedupe:
    def test_merges_doi_and_no_doi_same_title(self):
        items = [_item(title="Same Title", doi="10.1000/x"),
                 _item(title="Same Title", doi="")]
        merged = cc.dedupe(items)
        assert len(merged) == 1
        assert merged[0]["doi"] == "10.1000/x"

    def test_keeps_different_doi_same_title(self):
        items = [_item(title="Same Title", doi="10.1000/a"),
                 _item(title="Same Title", doi="10.1000/b")]
        assert len(cc.dedupe(items)) == 2


class TestQueries:
    def test_query_pubmed_flow_uses_articleids_value(self, monkeypatch):
        calls = []

        def fake(url, timeout, headers):
            calls.append(url)
            if "esearch.fcgi" in url:
                return json.dumps({"esearchresult": {"idlist": ["1"]}}).encode("utf-8")
            return json.dumps({"result": {"uids": ["1"], "1": {
                "title": "PubMed Paper", "pubdate": "2020",
                "articleids": [{"idtype": "doi", "value": "10.5000/PM"}],
                "authors": [],
            }}}).encode("utf-8")

        monkeypatch.setattr(cc, "_http_get", fake)
        records = cc.query_pubmed(_item(doi="10.5000/pm"), timeout=1, max_results=5, mailto="")
        assert records[0]["doi"] == "10.5000/pm"
        assert any("esummary.fcgi" in url for url in calls)

    def test_query_arxiv_parses_atom(self, monkeypatch):
        xml = (
            '<?xml version="1.0"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom">'
            "<entry><id>http://arxiv.org/abs/1</id><title>An arXiv Paper</title>"
            "<published>2020-01-01T00:00:00Z</published>"
            "<author><name>Frank</name></author></entry></feed>"
        ).encode("utf-8")
        monkeypatch.setattr(cc, "_http_get", lambda url, timeout, headers: xml)
        records = cc.query_arxiv(_item(title="An arXiv Paper"), timeout=1, max_results=5, mailto="")
        assert records[0]["title"] == "An arXiv Paper"
        assert records[0]["year"] == 2020
        assert records[0]["authors"] == ["Frank"]

    def test_query_openalex_parses_work(self, monkeypatch):
        payload = {"results": [{
            "title": "OpenAlex Paper", "doi": "https://doi.org/10.5000/OA",
            "publication_year": 2020,
            "authorships": [{"author": {"display_name": "Alice"}}],
        }]}
        monkeypatch.setattr(
            cc, "_http_get",
            lambda url, timeout, headers: json.dumps(payload).encode("utf-8"),
        )
        records = cc.query_openalex(_item(title="OpenAlex Paper"), timeout=1, max_results=5, mailto="")
        assert records[0]["doi"] == "10.5000/oa"
        assert records[0]["authors"] == ["Alice"]


class TestMatching:
    def test_title_normalization_ignores_width_punctuation_and_case(self):
        first = cc.normalize_title("  Ｇödel, Escher—Bach: An {Eternal} Golden Braid! ")
        second = cc.normalize_title("gödel escher bach an eternal golden braid")
        assert first == second
        assert cc.normalize_doi("https://doi.org/10.1000/ABC.") == "10.1000/abc"

    def test_doi_hit_is_found(self, monkeypatch):
        payload = _crossref_payload()

        def fake_get(url, timeout, headers):
            if "api.crossref.org/works/10.5555/attention" in url:
                return json.dumps(payload).encode("utf-8")
            return _empty(url, timeout, headers)

        monkeypatch.setattr(cc, "_http_get", fake_get)
        item = _item(title="Attention Is All You Need", doi="10.5555/attention",
                     authors=["Ashish Vaswani"], year=2017)
        candidates, errors = cc.gather_candidates(item, timeout=1, max_results=5)
        status, match, notes = cc.classify(item, candidates, errors)
        assert errors == []
        assert status == cc.STATUS_FOUND
        assert match["source"] == "crossref"
        assert notes == []

    def test_doi_hit_without_candidate_title_is_found(self):
        """DOI 命中且候选标题缺失时，不应因标题空白误判 MISMATCH。"""
        item = _item(title="Attention Is All You Need", doi="10.5555/attention")
        candidate = {"source": "crossref", "title": "", "doi": "10.5555/attention",
                     "authors": [], "year": None, "venue": "", "url": ""}
        status, match, notes = cc.classify(item, [candidate], [])
        assert status == cc.STATUS_FOUND
        assert match["doi"] == "10.5555/attention"
        assert notes == []

    def test_full_reference_line_matches_candidate_title(self):
        item = _item(
            title="Vaswani, A., et al. (2017). Attention is all you need. NeurIPS, 30, 5998-6008."
        )
        candidate = {"source": "crossref", "title": "Attention Is All You Need",
                     "doi": "10.5555/x", "authors": ["Vaswani, A."], "year": 2017,
                     "venue": "NeurIPS", "url": ""}
        status, match, notes = cc.classify(item, [candidate], [])
        assert status == cc.STATUS_FOUND
        assert match["title"] == "Attention Is All You Need"

    def test_doi_line_wrong_title_is_mismatch(self):
        item = cc.parse_lines(
            "- Smith, J. (2023). Quantum gravity in mice. https://doi.org/10.1038/nature12373"
        )[0]
        candidate = {"source": "crossref",
                     "title": "Multiplex Genome Engineering Using CRISPR/Cas Systems",
                     "doi": "10.1038/nature12373", "authors": [], "year": 2013,
                     "venue": "", "url": ""}
        status, match, notes = cc.classify(item, [candidate], [])
        assert status == cc.STATUS_MISMATCH
        assert any("标题" in note for note in notes)

    def test_bare_doi_is_found_with_warning(self):
        item = cc.parse_lines("- https://doi.org/10.1038/nature12373")[0]
        candidate = {"source": "crossref", "title": "Something",
                     "doi": "10.1038/nature12373", "authors": [], "year": None,
                     "venue": "", "url": ""}
        status, match, notes = cc.classify(item, [candidate], [])
        assert status == cc.STATUS_FOUND
        assert any("仅核对 DOI" in note for note in notes)

    def test_input_doi_with_no_doi_candidate_is_mismatch(self):
        item = _item(title="A Book", doi="10.9999/fake")
        candidate = {"source": "openalex", "title": "A Book", "doi": "",
                     "authors": [], "year": None, "venue": "", "url": ""}
        status, match, notes = cc.classify(item, [candidate], [])
        assert status == cc.STATUS_MISMATCH
        assert any("无 DOI" in note for note in notes)

    def test_similar_title_with_different_author_is_mismatch(self, monkeypatch):
        message = _crossref_payload(author=[{"family": "Doe", "given": "Jane"}])["message"]

        def fake_get(url, timeout, headers):
            if "api.crossref.org/works?" in url:
                return json.dumps({"message": {"items": [message]}}).encode("utf-8")
            return _empty(url, timeout, headers)

        monkeypatch.setattr(cc, "_http_get", fake_get)
        item = _item(title="Attention Is All You Need", authors=["Ashish Vaswani"], year=2017)
        candidates, errors = cc.gather_candidates(item, timeout=1, max_results=5)
        status, match, notes = cc.classify(item, candidates, errors)
        assert status == cc.STATUS_MISMATCH
        assert match["source"] == "crossref"
        assert any("作者" in note for note in notes)

    def test_all_sources_empty_is_not_found(self, monkeypatch):
        monkeypatch.setattr(cc, "_http_get", _empty)
        item = _item(title="A Study That Does Not Exist", authors=["Nobody"], year=2024)
        candidates, errors = cc.gather_candidates(item, timeout=1, max_results=5)
        assert candidates == []
        assert errors == []
        status, match, notes = cc.classify(item, candidates, errors)
        assert status == cc.STATUS_NOT_FOUND
        assert match is None
        assert "无结果" in notes[0]

    def test_network_failure_is_unverifiable(self, monkeypatch):
        def boom(url, timeout, headers):
            raise urllib.error.URLError("network down")

        monkeypatch.setattr(cc, "_http_get", boom)
        item = _item(title="Attention Is All You Need", doi="10.5555/attention")
        candidates, errors = cc.gather_candidates(item, timeout=1, max_results=5)
        assert candidates == []
        assert len(errors) == 4
        status, match, notes = cc.classify(item, candidates, errors)
        assert status == cc.STATUS_UNVERIFIABLE
        assert match is None
        assert any("不可用" in note for note in notes)


class TestReport:
    def test_render_markdown_includes_table_and_escaped_pipes(self):
        item = _item(title="A | B", doi="10.1000/x")
        match = {"source": "crossref", "title": "A | B", "doi": "10.1000/x",
                 "authors": ["Smith, Jane"], "year": 2020, "venue": "J", "url": ""}
        entry = {"index": 1, "input": item, "status": cc.STATUS_MISMATCH,
                 "source": "crossref", "match": match,
                 "notes": ["作者姓氏不一致：smith vs doe"]}
        report = cc.build_report("refs.bib", [entry])
        markdown = cc.render_markdown(report)
        assert "| # | 输入条目 | 状态 | 来源 | 匹配标题 | DOI | 作者 / 年份 | 差异说明 |" in markdown
        assert "MISMATCH" in markdown
        assert "A \\| B" in markdown
        assert "smith vs doe" in markdown
        assert "NOT_FOUND" in markdown

    def test_offline_fixture_and_strict_exit(self, tmp_path):
        refs = tmp_path / "refs.md"
        refs.write_text("- Missing Paper Without DOI\n", encoding="utf-8")
        fixture = tmp_path / "fixture.json"
        fixture.write_text('{"records": []}', encoding="utf-8")
        out_md = tmp_path / "report.md"
        out_json = tmp_path / "report.json"
        code = cc.main([
            "--input", str(refs), "--offline", str(fixture),
            "--out-md", str(out_md), "--out-json", str(out_json), "--strict",
        ])
        assert code == 1
        markdown = out_md.read_text(encoding="utf-8")
        assert "| 1 |" in markdown
        assert "| NOT_FOUND |" in markdown
        data = json.loads(out_json.read_text(encoding="utf-8"))
        assert data["summary"]["total"] == 1
        assert data["summary"]["NOT_FOUND"] == 1
        assert data["offline"] is True

    def test_empty_input_warns(self, tmp_path, capsys):
        refs = tmp_path / "empty.md"
        refs.write_text("", encoding="utf-8")
        fixture = tmp_path / "fixture.json"
        fixture.write_text('{"records": []}', encoding="utf-8")
        code = cc.main([
            "--input", str(refs), "--offline", str(fixture),
            "--out-md", str(tmp_path / "report.md"),
        ])
        assert code == 0
        assert "未解析到任何参考文献条目" in capsys.readouterr().err

    def test_main_creates_output_parent_dirs(self, tmp_path):
        refs = tmp_path / "refs.md"
        refs.write_text("- Missing Paper Without DOI\n", encoding="utf-8")
        fixture = tmp_path / "fixture.json"
        fixture.write_text('{"records": []}', encoding="utf-8")
        out_md = tmp_path / "nested" / "review" / "report.md"
        out_json = tmp_path / "nested" / "review" / "report.json"
        code = cc.main([
            "--input", str(refs), "--offline", str(fixture),
            "--out-md", str(out_md), "--out-json", str(out_json),
        ])
        assert code == 0
        assert out_md.is_file()
        assert out_json.is_file()

    def test_offline_fixture_record_normalization(self, tmp_path):
        fixture = tmp_path / "fixture.json"
        fixture.write_text(json.dumps({"records": [{
            "source": "openalex",
            "title": "Attention Is All You Need",
            "doi": "https://doi.org/10.5555/ATTENTION",
            "authors": "Ashish Vaswani; Noam Shazeer",
            "year": "2017",
        }]}), encoding="utf-8")
        records = cc.load_fixture(fixture)
        assert records[0]["doi"] == "10.5555/attention"
        assert records[0]["authors"] == ["Ashish Vaswani", "Noam Shazeer"]
        assert records[0]["year"] == 2017