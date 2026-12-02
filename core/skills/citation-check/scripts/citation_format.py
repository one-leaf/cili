"""把 BibTeX 参考文献格式化为常见学术样式，并报告缺字段。

用法：
    python citation_format.py --input refs.bib --style apa7 --out refs.md
    python citation_format.py --input refs.bib --style gb7714
支持：apa7 / gb7714 / ieee / chicago / vancouver。

这是“格式化初稿 + 缺字段检查”，不是完整样式引擎；学校/期刊模板优先。
仅标准库；BibTeX 解析复用同目录 citation_check.py。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import citation_check as cc

STYLES = ("apa7", "gb7714", "ieee", "chicago", "vancouver")
TYPE_MARK = {
    "article": "J", "book": "M", "inproceedings": "C", "conference": "C",
    "incollection": "C", "proceedings": "C", "phdthesis": "D",
    "mastersthesis": "D", "techreport": "R", "report": "R",
    "online": "EB/OL", "electronic": "EB/OL", "www": "EB/OL",
    "dataset": "DS", "software": "CP", "standard": "S", "misc": "Z",
}


def _field(entry: dict, *names: str) -> str:
    fields = entry.get("fields") or {}
    for name in names:
        value = fields.get(name)
        if value:
            return cc._clean_text(value)
    return ""


def _year(entry: dict) -> str:
    return _field(entry, "year", "date")


def _title(entry: dict) -> str:
    return _field(entry, "title").rstrip(".")


def _venue(entry: dict) -> str:
    return _field(entry, "journal", "booktitle", "publisher", "institution", "school")


def _split_authors(entry: dict) -> list[str]:
    raw = _field(entry, "author", "editor")
    return [name.strip() for name in re.split(r"\s+and\s+", raw) if name.strip()]


def _author_parts(name: str) -> tuple[str, str]:
    name = name.strip()
    if "," in name:
        family, given = name.split(",", 1)
    else:
        parts = name.split()
        if len(parts) <= 1:
            return name, ""
        family, given = parts[-1], " ".join(parts[:-1])
    return family.strip(), given.strip()


def _initials(given: str) -> str:
    parts = re.split(r"[\s.-]+", given.strip())
    return " ".join(f"{part[0].upper()}." for part in parts if part)


def _apa_author(name: str) -> str:
    family, given = _author_parts(name)
    initials = _initials(given)
    return f"{family}, {initials}" if initials else family


def _apa_authors(names: list[str]) -> str:
    formatted = [_apa_author(name) for name in names]
    if not formatted:
        return ""
    if len(formatted) == 1:
        return formatted[0]
    if len(formatted) <= 20:
        return ", ".join(formatted[:-1]) + ", & " + formatted[-1]
    return ", ".join(formatted[:19]) + ", ... " + formatted[-1]


def _initial_family(name: str) -> str:
    family, given = _author_parts(name)
    initials = "".join(part[0].upper() for part in re.split(r"[\s.-]+", given) if part)
    return f"{initials} {family}".strip()


def _doi(entry: dict) -> str:
    doi = cc.normalize_doi(_field(entry, "doi"))
    return f"https://doi.org/{doi}" if doi else ""


def _pages(entry: dict) -> str:
    return _field(entry, "pages").replace("--", "–")


def _volume_issue(entry: dict) -> tuple[str, str]:
    return _field(entry, "volume"), _field(entry, "number", "issue")


def _warn(entry: dict, warnings: list[str]) -> None:
    key = entry.get("key") or "?"
    if not _title(entry):
        warnings.append(f"{key}: 缺 title")
    if not _year(entry):
        warnings.append(f"{key}: 缺 year")
    if entry.get("type") in {"article", "inproceedings", "conference"} and not _venue(entry):
        warnings.append(f"{key}: 缺期刊/会议名")


def format_apa(entry: dict) -> str:
    authors = _apa_authors(_split_authors(entry))
    year = _year(entry) or "n.d."
    title = _title(entry) or "[题名待补]"
    venue = _venue(entry)
    volume, issue = _volume_issue(entry)
    pages = _pages(entry)
    doi = _doi(entry)
    if entry.get("type") in {"article"} and venue:
        vol = f"{volume}({issue})" if issue else volume
        tail = f"*{venue}*"
        if vol:
            tail += f", {vol}"
        if pages:
            tail += f", {pages}"
        text = f"{authors} ({year}). {title}. {tail}."
    elif venue:
        text = f"{authors} ({year}). {title}. {venue}."
    else:
        text = f"{authors} ({year}). {title}."
    if doi:
        text += f" {doi}"
    if entry.get("type") in {"online", "electronic", "www"}:
        url = _field(entry, "url")
        if url and url not in text:
            text += f" {url}"
    return re.sub(r"\s+", " ", text).strip()


def format_gb7714(entry: dict) -> str:
    authors = ", ".join(_split_authors(entry)) or "[作者待补]"
    if len(_split_authors(entry)) > 3:
        authors = ", ".join(_split_authors(entry)[:3]) + ", 等"
    year = _year(entry) or "[年份待补]"
    title = _title(entry) or "[题名待补]"
    mark = TYPE_MARK.get(entry.get("type", ""), "Z")
    venue = _venue(entry)
    volume, issue = _volume_issue(entry)
    pages = _pages(entry)
    doi = _doi(entry)
    if mark == "J" and venue:
        vol = f"{volume}({issue})" if issue else volume
        tail = f"{venue}, {year}"
        if vol:
            tail += f", {vol}"
        if pages:
            tail += f": {pages}"
        text = f"{authors}. {title}[J]. {tail}."
    elif mark == "M" and venue:
        text = f"{authors}. {title}[M]. {venue}, {year}."
    elif mark == "D" and venue:
        text = f"{authors}. {title}[D]. {venue}, {year}."
    elif mark == "EB/OL":
        url = _field(entry, "url") or doi
        text = f"{authors}. {title}[EB/OL]. {url or '[URL 待补]'}."
    elif venue:
        text = f"{authors}. {title}[{mark}]. {venue}, {year}."
    else:
        text = f"{authors}. {title}[{mark}]. {year}."
    if doi and mark not in {"EB/OL"}:
        text += f" {doi}."
    return re.sub(r"\s+", " ", text).strip()


def format_ieee(entry: dict, index: int) -> str:
    authors = ", ".join(_initial_family(name) for name in _split_authors(entry)) or "[作者待补]"
    year = _year(entry) or "[年份待补]"
    title = _title(entry) or "[题名待补]"
    venue = _venue(entry)
    volume, issue = _volume_issue(entry)
    pages = _pages(entry)
    doi = _doi(entry)
    if entry.get("type") == "book":
        text = f"[{index}] {authors}, *{title}*. {venue + ', ' if venue else ''}{year}."
    else:
        text = f'[{index}] {authors}, "{title},"'
        if venue:
            text += f" *{venue}*"
        if volume:
            text += f", vol. {volume}"
        if issue:
            text += f", no. {issue}"
        if pages:
            text += f", pp. {pages}"
        text += f", {year}."
    if doi:
        text += f" doi: {doi}."
    return re.sub(r"\s+", " ", text).strip()


def format_chicago(entry: dict) -> str:
    names = []
    for name in _split_authors(entry):
        family, given = _author_parts(name)
        names.append(f"{family}, {given}".strip(", "))
    authors = "; ".join(names) or "[作者待补]"
    year = _year(entry) or "[年份待补]"
    title = _title(entry) or "[题名待补]"
    venue = _venue(entry)
    volume, issue = _volume_issue(entry)
    pages = _pages(entry)
    doi = _doi(entry)
    if entry.get("type") == "book":
        text = f"{authors}. *{title}*. {venue + ', ' if venue else ''}{year}."
    else:
        text = f'{authors}. "{title}."'
        if venue:
            text += f" *{venue}*"
        if volume:
            text += f" {volume}"
        if issue:
            text += f", no. {issue}"
        text += f" ({year})"
        if pages:
            text += f": {pages}"
        text += "."
    if doi:
        text += f" {doi}."
    return re.sub(r"\s+", " ", text).strip()


def format_vancouver(entry: dict) -> str:
    authors = []
    for name in _split_authors(entry):
        family, given = _author_parts(name)
        initials = "".join(part[0].upper() for part in re.split(r"[\s.-]+", given) if part)
        authors.append(f"{family} {initials}".strip())
    author_text = ", ".join(authors) or "[作者待补]"
    year = _year(entry) or "[年份待补]"
    title = _title(entry) or "[题名待补]"
    venue = _venue(entry)
    volume, issue = _volume_issue(entry)
    pages = _pages(entry)
    doi = _doi(entry)
    if entry.get("type") == "book":
        text = f"{author_text}. {title}. {venue + '; ' if venue else ''}{year}."
    else:
        text = f"{author_text}. {title}."
        if venue:
            text += f" {venue}."
        vol = f"{volume}({issue})" if issue else volume
        text += f" {year}"
        if vol:
            text += f";{vol}"
        if pages:
            text += f":{pages}"
        text += "."
    if doi:
        text += f" doi: {doi}."
    return re.sub(r"\s+", " ", text).strip()


def format_entry(entry: dict, style: str, index: int) -> str:
    if style == "apa7":
        return format_apa(entry)
    if style == "gb7714":
        return format_gb7714(entry)
    if style == "ieee":
        return format_ieee(entry, index)
    if style == "chicago":
        return format_chicago(entry)
    if style == "vancouver":
        return format_vancouver(entry)
    raise ValueError(f"未知样式：{style}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="把 BibTeX 格式化为常见学术样式")
    parser.add_argument("--input", required=True, help=".bib 文件")
    parser.add_argument("--style", choices=STYLES, default="apa7", help="目标样式")
    parser.add_argument("--out", help="Markdown 输出路径；省略时打印到 stdout")
    args = parser.parse_args(argv)
    try:
        text = Path(args.input).read_text(encoding="utf-8-sig")
    except OSError as exc:
        parser.error(f"读取失败：{exc}")
    entries = [entry for entry in cc.parse_bib_entries(text)
               if entry["type"] not in cc.SKIP_BIB_TYPES]
    warnings: list[str] = []
    lines = [f"# 参考文献（{args.style}）", ""]
    for index, entry in enumerate(entries, start=1):
        _warn(entry, warnings)
        formatted = format_entry(entry, args.style, index)
        # IEEE 条目自带 [n]，不要再加 "n. "。
        lines.append(formatted if args.style == "ieee" else f"{index}. {formatted}")
    if not entries:
        warnings.append("没有解析到条目")
    if warnings:
        lines += ["", "## 缺字段/警告", ""] + [f"- {warning}" for warning in warnings]
    report = "\n".join(lines) + "\n"
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(report, encoding="utf-8")
    else:
        print(report, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())