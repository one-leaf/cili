"""引用格式化脚本测试：常见样式、缺字段警告、未知样式。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPTS = (
    Path(__file__).resolve().parents[1]
    / "core" / "skills" / "citation-check" / "scripts"
)
sys.path.insert(0, str(SCRIPTS))

import citation_check  # noqa: E402


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fmt = _load("citation_format")

BIB = """
@article{cong2013,
  title = {Multiplex Genome Engineering Using CRISPR/Cas Systems},
  author = {Cong, Le and Ran, F. Ann},
  year = {2013},
  journal = {Science},
  volume = {339},
  number = {6121},
  pages = {819--823},
  doi = {10.1126/science.1231143}
}
@book{knuth1997,
  title = {The Art of Computer Programming},
  author = {Knuth, Donald E.},
  year = {1997},
  publisher = {Addison-Wesley}
}
@online{who2024,
  title = {World Health Report},
  author = {World Health Organization},
  year = {2024},
  url = {https://example.org/report}
}
"""


def _write(tmp_path: Path) -> Path:
    path = tmp_path / "refs.bib"
    path.write_text(BIB, encoding="utf-8")
    return path


@pytest.fixture
def refs_path(tmp_path):
    return _write(tmp_path)


def test_apa7_formats_article_with_doi(refs_path, capsys):
    assert fmt.main(["--input", str(refs_path), "--style", "apa7"]) == 0
    output = capsys.readouterr().out
    assert "(2013)." in output
    assert "*Science*" in output
    assert "https://doi.org/10.1126/science.1231143" in output
    assert "Knuth, D. E." in output


def test_gb7714_marks_article_book_online(refs_path, capsys):
    assert fmt.main(["--input", str(refs_path), "--style", "gb7714"]) == 0
    output = capsys.readouterr().out
    assert "[J]" in output
    assert "[M]" in output
    assert "[EB/OL]" in output
    assert "Science, 2013" in output


def test_ieee_uses_bracket_number_once(refs_path, capsys):
    assert fmt.main(["--input", str(refs_path), "--style", "ieee"]) == 0
    output = capsys.readouterr().out
    assert output.count("[1]") == 1
    assert '"Multiplex Genome Engineering Using CRISPR/Cas Systems,"' in output
    assert "vol. 339" in output


def test_chicago_and_vancouver(refs_path, capsys):
    assert fmt.main(["--input", str(refs_path), "--style", "chicago"]) == 0
    chicago = capsys.readouterr().out
    assert '"Multiplex Genome Engineering Using CRISPR/Cas Systems."' in chicago
    assert fmt.main(["--input", str(refs_path), "--style", "vancouver"]) == 0
    vancouver = capsys.readouterr().out
    assert "Cong L, Ran FA" in vancouver
    assert "2013;339(6121):819" in vancouver


def test_missing_year_warning(tmp_path, capsys):
    path = tmp_path / "refs.bib"
    path.write_text("@misc{x, title = {No Year}}\n", encoding="utf-8")
    assert fmt.main(["--input", str(path), "--style", "apa7"]) == 0
    output = capsys.readouterr().out
    assert "缺 year" in output
    assert "n.d." in output


def test_unknown_style_rejected(refs_path):
    with pytest.raises(SystemExit) as exc:
        fmt.main(["--input", str(refs_path), "--style", "mla"])
    assert exc.value.code == 2


def test_parse_bib_entries_keeps_fields():
    entries = citation_check.parse_bib_entries(BIB)
    article = next(entry for entry in entries if entry["key"] == "cong2013")
    assert article["type"] == "article"
    assert article["fields"]["journal"] == "Science"
    assert article["fields"]["volume"] == "339"