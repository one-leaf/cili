"""引用核查：解析参考文献，查询开放数据源，生成存在性与元数据比对报告。

用法：
    python citation_check.py --input refs.bib --out-md report.md --out-json report.json
    python citation_check.py --input refs.md --offline fixture.json
    python citation_check.py --input refs.csv --strict
仅标准库；所有网络失败归类为 UNVERIFIABLE，不当成 NOT_FOUND。
"""

from __future__ import annotations

import argparse
import csv
import difflib
import html
import io
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

STATUSES = ("FOUND", "NOT_FOUND", "MISMATCH", "UNVERIFIABLE")
STATUS_FOUND, STATUS_NOT_FOUND, STATUS_MISMATCH, STATUS_UNVERIFIABLE = STATUSES
TITLE_THRESHOLD, WEAK_THRESHOLD = 0.90, 0.85
POLITE_PAUSE = 0.2
ATOM_NS, ARXIV_NS = "{http://www.w3.org/2005/Atom}", "{http://arxiv.org/schemas/atom}"
DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+", re.IGNORECASE)
LIST_PREFIX_RE = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+|\[\d+\]\s*)")
SKIP_BIB_TYPES = {"comment", "string", "preamble"}

def _clean_text(value) -> str:
    if value is None:
        return ""
    # 只剥有标签名的 HTML/JATS 标记；保留 "p < 0.05 > baseline" 这类数学文本。
    text = re.sub(r"</?[A-Za-z][A-Za-z0-9:_-]*(?:\s[^<>]*)?>", " ", str(value))
    text = html.unescape(text)
    text = re.sub(r"\\[a-zA-Z]+", "", text).replace("\\", "")
    text = text.replace("{", "").replace("}", "").replace("~", " ")
    return re.sub(r"\s+", " ", text).strip()
def normalize_doi(value) -> str:
    text = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)", "",
                  _clean_text(value), flags=re.IGNORECASE)
    return text.rstrip(".,;:)]}").strip().lower()
def normalize_title(value) -> str:
    text = unicodedata.normalize("NFKC", _clean_text(value)).lower()
    return re.sub(r"[\W_]+", "", text)
def title_similarity(left, right) -> float:
    first, second = normalize_title(left), normalize_title(right)
    return difflib.SequenceMatcher(None, first, second).ratio() if first and second else 0.0


def title_match_score(input_title, candidate_title) -> float:
    """标题相似度 + 整行引用包含匹配。

    `.md` / `.txt` 常把作者、年份、刊名和标题写在同一行；这时整行与
    候选标题的 SequenceMatcher 很低，但候选标题其实是整行的子串。
    """
    similarity = title_similarity(input_title, candidate_title)
    normalized_candidate = normalize_title(candidate_title)
    normalized_input = normalize_title(input_title)
    if not normalized_candidate or not normalized_input:
        return similarity
    has_cjk = any("一" <= ch <= "鿿" for ch in normalized_candidate)
    min_length = 8 if has_cjk else 16
    if len(normalized_candidate) >= min_length and normalized_candidate in normalized_input:
        return max(similarity, 0.98)
    return similarity

def split_authors(value) -> list[str]:
    if isinstance(value, (list, tuple)):
        raw = [str(item) for item in value]
    else:
        text = _clean_text(value)
        raw = re.split(r"\s+and\s+|;|；|、", text) if text else []
    authors = []
    for name in raw:
        name = re.sub(r"\bet al\.?", "", name, flags=re.IGNORECASE).strip(" ,")
        if name:
            authors.append(name)
    return authors
def surnames(value) -> list[str]:
    result = []
    for name in split_authors(value):
        parts = name.split()
        if "," in name:
            surname = name.split(",", 1)[0]
        elif len(parts) >= 2 and len(parts[-1].rstrip(".")) <= 2:
            surname = parts[0]
        else:
            surname = parts[-1] if parts else name
        folded = unicodedata.normalize("NFKD", surname)
        folded = "".join(ch for ch in folded if not unicodedata.combining(ch)).lower()
        key = re.sub(r"[^a-z0-9㐀-鿿]", "", folded)
        if key:
            result.append(key)
    return result
def extract_year(value):
    if isinstance(value, int):
        return value
    match = re.search(r"\b(1[89]\d{2}|20\d{2})\b", str(value or ""))
    return int(match.group(1)) if match else None

def _record(source, title="", doi="", authors=None, year=None, venue="", url=""):
    title, doi = _clean_text(title), normalize_doi(doi)
    if not title and not doi:
        return None
    return {"source": source, "title": title, "doi": doi,
            "authors": split_authors(authors or []), "year": extract_year(year),
            "venue": _clean_text(venue), "url": str(url or "")}
def _item(title="", doi="", authors=None, year=None, venue="", raw=""):
    record = _record("input", title, doi, authors, year, venue) or {
        "source": "input", "title": "", "doi": "", "authors": [],
        "year": None, "venue": "", "url": ""}
    record["raw"] = _clean_text(raw)
    return record

# ---------------------------------------------------------------- 输入解析
def _bib_fields(body: str) -> dict:
    pattern = r"([A-Za-z][\w-]*)\s*=\s*(\{(?:[^{}]|\{[^{}]*\})*\}|\"[^\"]*\"|[^,\n]+)"
    fields = {}
    for match in re.finditer(pattern, body):
        value = match.group(2).strip()
        if value[:1] in ("{", '"'):
            value = value[1:-1]
        fields[match.group(1).lower()] = value.strip()
    return fields

def parse_bib_entries(text: str) -> list[dict]:
    """解析 BibTeX 原始条目：type / key / fields / body。

    保留全部字段，供格式化和正文审计使用；``parse_bibtex`` 只取核查需要的子集。
    """
    entries, pos = [], 0
    while True:
        start = text.find("@", pos)
        if start < 0:
            break
        match = re.match(r"@([A-Za-z]+)\s*\{", text[start:])
        if not match:
            pos = start + 1
            continue
        entry_type, body_start = match.group(1).lower(), start + match.end()
        depth, end = 1, body_start
        while end < len(text) and depth:
            depth += 1 if text[end] == "{" else (-1 if text[end] == "}" else 0)
            end += 1
        body, pos = text[body_start:end - 1], end
        key = body.split(",", 1)[0].strip()
        entries.append({
            "type": entry_type,
            "key": key,
            "fields": _bib_fields(body),
            "body": body.strip(),
        })
    return entries


def parse_bibtex(text: str) -> list[dict]:
    items = []
    for entry in parse_bib_entries(text):
        if entry["type"] in SKIP_BIB_TYPES:
            continue
        fields = entry["fields"]
        if fields.get("title") or fields.get("doi"):
            items.append(_item(
                title=fields.get("title", ""), doi=fields.get("doi", ""),
                authors=fields.get("author", ""), year=fields.get("year", ""),
                venue=(fields.get("journal") or fields.get("booktitle")
                       or fields.get("publisher") or fields.get("institution")
                       or fields.get("school") or ""),
                raw="@" + entry["type"] + "{" + entry["body"]))
    return items
def parse_csv(text: str) -> list[dict]:
    items = []
    for row in csv.DictReader(io.StringIO(text)):
        fields = {(key or "").strip().lower(): (value or "") for key, value in row.items()}
        if fields.get("title") or fields.get("doi"):
            items.append(_item(
                title=fields.get("title", ""), doi=fields.get("doi", ""),
                authors=fields.get("authors") or fields.get("author", ""),
                year=fields.get("year", ""),
                venue=fields.get("venue") or fields.get("journal") or fields.get("booktitle", "")))
    return items
def parse_lines(text: str) -> list[dict]:
    items = []
    for line in text.splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        body = LIST_PREFIX_RE.sub("", raw).strip()
        match = DOI_RE.search(body)
        if match:
            doi = match.group(0).rstrip(".,;:)]}")
            before = body[:match.start()].strip(" .;,")
            # DOI 前的 "https://doi.org/" / "doi:" 不是标题的一部分。
            before = re.sub(r"(?:https?://(?:dx\.)?doi\.org/|doi:\s*)$", "",
                            before, flags=re.IGNORECASE).strip(" .;,")
            after = body[match.end():].strip(" .;,")
            items.append(_item(doi=doi, title=before or after,
                               year=extract_year(body), raw=raw))
        elif body:
            items.append(_item(title=body, year=extract_year(body), raw=raw))
    return items


def _merge_input(target: dict, incoming: dict) -> None:
    """同一条目的有 DOI / 无 DOI 副本合并：只补空字段。"""
    for field in ("title", "doi", "authors", "year", "venue", "raw"):
        if not target.get(field) and incoming.get(field):
            target[field] = incoming[field]


def dedupe(items: list[dict]) -> list[dict]:
    """DOI 优先、否则规范化标题去重；有 DOI 与无 DOI 的同名条目合并。"""
    result: list[dict] = []
    by_doi: dict[str, int] = {}
    by_title: dict[str, list[int]] = {}
    for item in items:
        doi = normalize_doi(item.get("doi"))
        title = normalize_title(item.get("title"))
        index = by_doi.get(doi) if doi else None
        if index is None and title:
            candidates = by_title.get(title) or []
            # 同标题对应多个不同 DOI 时不按标题合并，避免任意归属。
            if len(candidates) == 1:
                candidate = candidates[0]
                existing_doi = normalize_doi(result[candidate].get("doi"))
                if not doi or not existing_doi or doi == existing_doi:
                    index = candidate
        if index is not None:
            _merge_input(result[index], item)
            merged = result[index]
            merged_doi = normalize_doi(merged.get("doi"))
            merged_title = normalize_title(merged.get("title"))
            if merged_doi:
                by_doi.setdefault(merged_doi, index)
            if merged_title and index not in by_title.setdefault(merged_title, []):
                by_title[merged_title].append(index)
            continue
        result.append(dict(item))
        new_index = len(result) - 1
        if doi:
            by_doi[doi] = new_index
        if title and new_index not in by_title.setdefault(title, []):
            by_title[title].append(new_index)
    return result
def _read_input(path) -> str:
    """优先 UTF-8，失败回退 GB18030（Windows 记事本/中文库导出常见）。"""
    data = Path(path).read_bytes()
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if encoding != "utf-8-sig":
            print(f"警告：输入按 {encoding} 解码：{path}", file=sys.stderr)
        return text
    print(f"警告：输入编码无法识别，按 UTF-8 替换字符解码：{path}", file=sys.stderr)
    return data.decode("utf-8", errors="replace")


def parse_input(path) -> list[dict]:
    file = Path(path)
    text = _read_input(path)
    if file.suffix.lower() == ".bib":
        items = parse_bibtex(text)
    elif file.suffix.lower() == ".csv":
        items = parse_csv(text)
    else:
        items = parse_lines(text)
    return dedupe(items)

def load_fixture(path) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if isinstance(data, dict) and "records" in data:
        rows = data.get("records") or []
    elif isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        rows = [{"source": source, **row} for source, value in data.items()
                if isinstance(value, list) for row in value if isinstance(row, dict)]
    else:
        raise ValueError("offline fixture 必须是 JSON 数组或对象")
    records = []
    for row in rows:
        record = _record(row.get("source") or "offline", row.get("title", ""), row.get("doi", ""),
                         row.get("authors") or row.get("author"), row.get("year"),
                         row.get("venue", ""), row.get("url", "")) if isinstance(row, dict) else None
        if record:
            records.append(record)
    return records

# ---------------------------------------------------------------- 数据源查询
def _user_agent(mailto: str) -> str:
    return "cili-citation-check/1.0" + (f" (mailto:{mailto})" if mailto else "")

def _http_get(url: str, timeout: float, headers: dict) -> bytes:
    """模块级 HTTP 入口；测试 monkeypatch 此函数即可完全离线。"""
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()
def _get_json(url: str, timeout: float, mailto: str) -> dict:
    headers = {"User-Agent": _user_agent(mailto), "Accept": "application/json"}
    return json.loads(_http_get(url, timeout, headers).decode("utf-8-sig"))
def _get_json_optional(url: str, timeout: float, mailto: str):
    try:
        return _get_json(url, timeout, mailto)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
def _query_text(item: dict) -> str:
    authors = split_authors(item.get("authors"))
    parts = [item.get("title", ""), authors[0] if authors else "", str(item.get("year") or "")]
    return " ".join(part for part in parts if part)
def _crossref_record(message: dict):
    authors = []
    for author in message.get("author") or []:
        if author.get("family"):
            authors.append(f"{author.get('given', '')} {author['family']}".strip())
        elif author.get("name"):
            authors.append(author["name"])
    date = ((message.get("issued") or {}).get("date-parts") or [[None]])[0]
    doi = normalize_doi(message.get("DOI", ""))
    return _record("crossref", (message.get("title") or [""])[0], doi, authors,
                   date[0] if date else None, (message.get("container-title") or [""])[0],
                   f"https://doi.org/{doi}" if doi else "")

def query_crossref(item: dict, timeout: float, max_results: int, mailto: str) -> list[dict]:
    doi = item.get("doi") or ""
    if doi:
        data = _get_json_optional(
            "https://api.crossref.org/works/" + urllib.parse.quote(doi, safe="/"), timeout, mailto)
        if data:
            record = _crossref_record(data.get("message") or {})
            if record:
                return [record]
    if not item.get("title"):
        return []
    params = {"query.bibliographic": _query_text(item), "rows": str(max_results)}
    if mailto:
        params["mailto"] = mailto
    data = _get_json("https://api.crossref.org/works?" + urllib.parse.urlencode(params), timeout, mailto)
    return [rec for rec in (_crossref_record(msg)
                            for msg in (data.get("message") or {}).get("items") or []) if rec]
def _openalex_record(work: dict):
    venue = ((work.get("primary_location") or {}).get("source") or {}).get("display_name") or ""
    return _record("openalex", work.get("title") or work.get("display_name") or "",
                   work.get("doi", ""), [(authorship.get("author") or {}).get("display_name") or ""
                                         for authorship in work.get("authorships") or []],
                   work.get("publication_year"), venue, work.get("id", ""))

def query_openalex(item: dict, timeout: float, max_results: int, mailto: str) -> list[dict]:
    doi = item.get("doi") or ""
    base = "https://api.openalex.org/works"
    if doi:
        data = _get_json_optional(base + "/doi:" + urllib.parse.quote(doi, safe=":/"), timeout, mailto)
        if data:
            record = _openalex_record(data)
            if record:
                return [record]
    if not item.get("title"):
        return []
    params = {"search": _query_text(item), "per-page": str(max_results)}
    if mailto:
        params["mailto"] = mailto
    data = _get_json(base + "?" + urllib.parse.urlencode(params), timeout, mailto)
    return [rec for rec in (_openalex_record(work) for work in data.get("results") or []) if rec]

def query_arxiv(item: dict, timeout: float, max_results: int, mailto: str) -> list[dict]:
    if not item.get("title"):
        return []
    title = item["title"].replace('"', " ").strip()
    params = {"search_query": f'ti:"{title}"', "start": "0",
              "max_results": str(max_results)}
    headers = {"User-Agent": _user_agent(mailto), "Accept": "application/atom+xml"}
    root = ET.fromstring(_http_get(
        "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(params), timeout, headers))
    records = []
    for entry in root.findall(f"{ATOM_NS}entry"):
        record = _record("arxiv", entry.findtext(f"{ATOM_NS}title") or "",
                         entry.findtext(f"{ARXIV_NS}doi") or "",
                         [a.findtext(f"{ATOM_NS}name") or "" for a in entry.findall(f"{ATOM_NS}author")],
                         entry.findtext(f"{ATOM_NS}published") or "", "arXiv",
                         entry.findtext(f"{ATOM_NS}id") or "")
        if record:
            records.append(record)
    return records
def _pubmed_record(record: dict):
    doi = next((normalize_doi(item.get("value", "")) for item in record.get("articleids") or []
                if item.get("idtype") == "doi"), "")
    uid = str(record.get("uid") or "")
    return _record("pubmed", record.get("title") or "", doi,
                   [item.get("name", "") for item in record.get("authors") or []],
                   record.get("pubdate"), record.get("fulljournalname") or record.get("source") or "",
                   f"https://pubmed.ncbi.nlm.nih.gov/{uid}/" if uid else "")

def query_pubmed(item: dict, timeout: float, max_results: int, mailto: str) -> list[dict]:
    if item.get("doi"):
        term = f"{item['doi']}[doi]"
    elif item.get("title"):
        title = item["title"].replace('"', " ").strip()
        term = f'"{title}"[Title]'
    else:
        return []
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    params = {"db": "pubmed", "retmode": "json", "retmax": str(max_results), "term": term}
    if mailto:
        params["email"] = mailto
    data = _get_json(base + "/esearch.fcgi?" + urllib.parse.urlencode(params), timeout, mailto)
    ids = (data.get("esearchresult") or {}).get("idlist") or []
    if not ids:
        return []
    params = {"db": "pubmed", "retmode": "json", "id": ",".join(ids)}
    if mailto:
        params["email"] = mailto
    data = _get_json(base + "/esummary.fcgi?" + urllib.parse.urlencode(params), timeout, mailto)
    result = data.get("result") or {}
    return [rec for rec in (_pubmed_record(result.get(uid) or {}) for uid in ids) if rec]

SOURCES = {"crossref": query_crossref, "openalex": query_openalex,
           "arxiv": query_arxiv, "pubmed": query_pubmed}
DEFAULT_SOURCES = tuple(SOURCES)


def gather_candidates(item: dict, timeout: float = 20.0, max_results: int = 5,
                      mailto: str = "", offline_records=None, pause: float = 0.0,
                      sources=None):
    if offline_records is not None:
        return list(offline_records), []
    selected = [(name, SOURCES[name]) for name in (sources or DEFAULT_SOURCES)]
    candidates, errors = [], []
    for index, (name, query) in enumerate(selected):
        try:
            candidates.extend(query(item, timeout, max_results, mailto))
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                errors.append(f"{name}: HTTP {exc.code}")
        except Exception as exc:  # 网络、超时、JSON/XML 解析都算不可判定
            errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:120]}")
        if pause and index < len(selected) - 1:
            time.sleep(pause)
    return candidates, errors

# ---------------------------------------------------------------- 状态判定
def _short_list(values, limit: int = 3) -> str:
    values = list(values)
    return ", ".join(values[:limit]) + (" 等" if len(values) > limit else "")

def _metadata_notes(item: dict, candidate: dict) -> list[str]:
    notes = []
    input_doi, record_doi = normalize_doi(item.get("doi")), normalize_doi(candidate.get("doi"))
    if input_doi and record_doi and input_doi != record_doi:
        notes.append(f"DOI 不一致：输入 {input_doi}，记录 {record_doi}")
    if input_doi and not record_doi:
        notes.append("输入有 DOI，但匹配记录无 DOI，无法核对输入 DOI")
    input_names, record_names = set(surnames(item.get("authors"))), set(surnames(candidate.get("authors")))
    if input_names and record_names and not (input_names & record_names):
        notes.append("作者姓氏不一致：" + _short_list(sorted(input_names))
                     + " vs " + _short_list(sorted(record_names)))
    input_year, record_year = extract_year(item.get("year")), extract_year(candidate.get("year"))
    if input_year and record_year and abs(input_year - record_year) >= 2:
        notes.append(f"年份不一致：输入 {input_year}，记录 {record_year}")
    return notes

def classify(item: dict, candidates: list[dict], errors=None, threshold: float = TITLE_THRESHOLD):
    """返回 (状态, 最佳候选或 None, 差异说明列表)。"""
    errors = errors or []
    if not item.get("doi") and not item.get("title"):
        return STATUS_UNVERIFIABLE, None, ["缺少 DOI 与标题"]
    if not candidates:
        if errors:
            return STATUS_UNVERIFIABLE, None, ["数据源不可用：" + "；".join(errors)]
        return STATUS_NOT_FOUND, None, ["所有数据源均无结果"]
    doi = normalize_doi(item.get("doi"))
    if doi:
        for candidate in candidates:
            if normalize_doi(candidate.get("doi")) != doi:
                continue
            notes = _metadata_notes(item, candidate)
            warnings = []
            if not item.get("title") and not item.get("authors") and not item.get("year"):
                warnings.append("仅核对 DOI 是否存在，未核对标题/作者/年份")
            if item.get("title") and candidate.get("title"):
                similarity = title_match_score(item.get("title"), candidate.get("title"))
                if similarity < 0.60:
                    notes.append(f"DOI 命中，但输入标题与记录标题相似度仅 {similarity:.2f}")
            return (STATUS_MISMATCH if notes else STATUS_FOUND), candidate, notes + warnings
    if item.get("title"):
        best_similarity, best = max(
            ((title_match_score(item.get("title"), c.get("title")), c) for c in candidates),
            key=lambda pair: pair[0])
    else:
        best_similarity, best = 0.0, candidates[0]
    if best_similarity >= threshold:
        notes = _metadata_notes(item, best)
        return (STATUS_MISMATCH if notes else STATUS_FOUND), best, notes
    if best_similarity >= WEAK_THRESHOLD:
        return STATUS_MISMATCH, best, [
            f"找到相近条目，但标题相似度 {best_similarity:.2f} 低于阈值 {threshold:.2f}"]
    if errors:
        return STATUS_UNVERIFIABLE, best, [
            "数据源不可用：" + "；".join(errors), f"最高标题相似度 {best_similarity:.2f}"]
    return STATUS_NOT_FOUND, None, [f"最高标题相似度 {best_similarity:.2f}"]

# ---------------------------------------------------------------- 报告输出

def build_report(input_path, entries: list[dict], offline: bool = False,
                 generated_at: str | None = None) -> dict:
    summary = {"total": len(entries)}
    for status in STATUSES:
        summary[status] = sum(1 for entry in entries if entry["status"] == status)
    return {"schema_version": "1.0",
            "generated_at": generated_at or time.strftime("%Y-%m-%d %H:%M:%S"),
            "input": str(input_path), "offline": bool(offline),
            "summary": summary, "items": entries}
def _cell(value, limit: int = 90) -> str:
    text = re.sub(r"\s+", " ", str(value if value is not None else "")).strip().replace("|", "\\|")
    return text if len(text) <= limit else text[:limit - 1] + "…"
def _input_label(item: dict) -> str:
    if item.get("title"):
        return item["title"]
    return "DOI: " + item["doi"] if item.get("doi") else item.get("raw") or "(空)"
def _authors_years(match: dict) -> str:
    if not match:
        return ""
    authors = match.get("authors") or []
    names = "; ".join(authors[:3]) + (" 等" if len(authors) > 3 else "")
    year = match.get("year")
    if names and year:
        return f"{names} ({year})"
    return names or (str(year) if year else "")

def render_markdown(report: dict) -> str:
    summary = report["summary"]
    lines = ["# 引用核查报告", "",
             f"- 输入：`{report['input']}`",
             f"- 模式：{'离线 fixture' if report['offline'] else '在线数据源'}",
             f"- 条目：{summary['total']}（FOUND {summary['FOUND']} / NOT_FOUND {summary['NOT_FOUND']} "
             f"/ MISMATCH {summary['MISMATCH']} / UNVERIFIABLE {summary['UNVERIFIABLE']}）",
             f"- 生成时间：{report['generated_at']}", "",
             "| # | 输入条目 | 状态 | 来源 | 匹配标题 | DOI | 作者 / 年份 | 差异说明 |",
             "|---|---|---|---|---|---|---|---|"]
    for entry in report["items"]:
        match = entry.get("match") or {}
        lines.append(
            f"| {entry['index']} | {_cell(_input_label(entry['input']))} | {entry['status']} | "
            f"{_cell(entry.get('source') or '-', 20)} | {_cell(match.get('title') or '-')} | "
            f"{_cell(match.get('doi') or '-', 60)} | {_cell(_authors_years(match), 70)} | "
            f"{_cell('；'.join(entry.get('notes') or []) or '-', 160)} |")
    lines += ["", "## 状态说明", "",
              "- `FOUND`：数据源命中，且未发现 DOI / 标题 / 作者 / 年份冲突。",
              "- `NOT_FOUND`：所有可用数据源都没有结果；可能是文献不存在、元数据有误，或数据源未覆盖。",
              "- `MISMATCH`：找到相近条目，但 DOI、标题、作者或年份存在冲突，需要人工核对。",
              "- `UNVERIFIABLE`：网络或数据源不可用、输入信息不足，无法判断；不等于不存在。", "",
              "本报告只核查引用是否存在及元数据是否一致，不做查重，也不判断论文观点是否正确。"]
    return "\n".join(lines) + "\n"
def render_json(report: dict) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2) + "\n"

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="核查参考文献是否真实存在，并比对 DOI / 标题 / 作者 / 年份。")
    parser.add_argument("--input", required=True, help=".bib / .csv / .md / .txt")
    parser.add_argument("--out-md", help="Markdown 报告路径；省略时打印到 stdout")
    parser.add_argument("--out-json", help="JSON 报告路径")
    parser.add_argument("--offline", help="离线 fixture JSON；给出时不联网")
    parser.add_argument("--mailto", default="", help="联系邮箱，用于 Crossref/OpenAlex 礼貌池")
    parser.add_argument("--timeout", type=float, default=20.0, help="单请求超时秒数")
    parser.add_argument("--max-results", type=int, default=5, help="每个来源最多返回条数（上限 100）")
    parser.add_argument("--sources", default=",".join(DEFAULT_SOURCES),
                        help="逗号分隔：crossref,openalex,arxiv,pubmed")
    parser.add_argument("--offset", type=int, default=0, help="从第几条开始核查（分批用）")
    parser.add_argument("--max-items", type=int, default=0, help="最多核查多少条（0 为全部）")
    parser.add_argument("--strict", action="store_true", help="有 NOT_FOUND/MISMATCH 时退出码 1")
    args = parser.parse_args(argv)
    sources = [name.strip() for name in args.sources.split(",") if name.strip()]
    unknown = [name for name in sources if name not in SOURCES]
    if not sources or unknown:
        parser.error("--sources 只能是：" + ", ".join(SOURCES))
    args.max_results = max(1, min(args.max_results, 100))
    try:
        items = parse_input(args.input)
        offline_records = load_fixture(args.offline) if args.offline else None
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    if not items:
        print("警告：未解析到任何参考文献条目；请检查输入格式与 CSV 表头。", file=sys.stderr)
    items = items[max(0, args.offset):]
    if args.max_items > 0:
        items = items[:args.max_items]
    entries = []
    for index, item in enumerate(items, start=1):
        candidates, errors = gather_candidates(
            item, args.timeout, args.max_results, args.mailto, offline_records,
            pause=POLITE_PAUSE, sources=sources)
        status, match, notes = classify(item, candidates, errors)
        entries.append({"index": index, "input": item, "status": status,
                        "source": (match or {}).get("source", ""), "match": match, "notes": notes})
    report = build_report(args.input, entries, offline=bool(args.offline))
    markdown = render_markdown(report)
    if args.out_md:
        out_md = Path(args.out_md)
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(markdown, encoding="utf-8")
    else:
        print(markdown, end="")
    if args.out_json:
        out_json = Path(args.out_json)
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(render_json(report), encoding="utf-8")
    summary = report["summary"]
    print(f"已核查 {summary['total']} 条：FOUND {summary['FOUND']} / NOT_FOUND {summary['NOT_FOUND']} "
          f"/ MISMATCH {summary['MISMATCH']} / UNVERIFIABLE {summary['UNVERIFIABLE']}",
          file=sys.stderr)
    if args.strict and (summary[STATUS_NOT_FOUND] or summary[STATUS_MISMATCH]):
        return 1
    return 0

if __name__ == "__main__":
    sys.exit(main())
