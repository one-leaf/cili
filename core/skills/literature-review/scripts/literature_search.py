"""文献检索：查询公开学术数据源，归一化记录、去重，输出 JSON/CSV。

支持 OpenAlex、Crossref、Semantic Scholar、arXiv（Atom）、PubMed（esearch+esummary）。
仅用标准库；网络请求集中在 ``_http_get``，测试可 monkeypatch。网络失败写入
``errors``，不会被静默当作空结果。

用法：
    python literature_search.py --query "文献综述" --sources openalex,crossref \
        --limit 20 --out-json docs/review/search.json --out-csv docs/review/search.csv

离线 fixture（--offline）按来源保存原始响应：
    {"sources": {
        "openalex": {...}, "crossref": {...}, "semantic_scholar": {...},
        "arxiv": "<Atom XML>",
        "pubmed": {"esearch": {...}, "esummary": {...}}
    }}
"""

from __future__ import annotations

import argparse
import csv
import difflib
import json
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

DEFAULT_SOURCES = ("openalex", "crossref")
ALL_SOURCES = ("openalex", "crossref", "semantic_scholar", "arxiv", "pubmed")
CSV_COLUMNS = ("title", "authors", "year", "doi", "venue", "abstract", "url",
               "source", "verification")
USER_AGENT = "cili-literature-review/1.0"
POLITE_PAUSE = 0.2
_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.I)
_ENTITY_RE = re.compile(r"&(#x?[0-9a-fA-F]+|[a-zA-Z]+);")
_ENTITIES = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'", "nbsp": " "}


def _http_get(url: str, timeout: float, headers: dict) -> bytes:
    """唯一的网络入口；测试通过 monkeypatch 本函数离线运行。"""
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _clean_text(value) -> str:
    """去 HTML/XML 标签、解常见实体、折叠空白。

    只剥有标签名的标记，保留 "p < 0.05 > baseline" 这类数学文本。
    """
    if value is None:
        return ""
    text = re.sub(r"</?[A-Za-z][A-Za-z0-9:_-]*(?:\s[^<>]*)?>", " ", str(value))

    def _entity(match: re.Match) -> str:
        name = match.group(1)
        if name.startswith("#"):
            try:
                code = int(name[2:], 16) if name[1:2].lower() == "x" else int(name[1:])
                return chr(code)
            except (ValueError, OverflowError):
                return " "
        return _ENTITIES.get(name.lower(), " ")

    text = _ENTITY_RE.sub(_entity, text)
    return " ".join(text.split())


def _normalize_doi(value) -> str:
    """DOI 统一为小写、去 https://doi.org/ 与 doi: 前缀；空值返回空串。"""
    if not value:
        return ""
    return _DOI_PREFIX_RE.sub("", str(value).strip()).strip().lower()


def _title_key(title) -> str:
    """标题去重键：NFKC、小写、去标签与标点空白。"""
    text = unicodedata.normalize("NFKC", _clean_text(title)).lower()
    return re.sub(r"[\W_]+", "", text)


def _year_from(value):
    if isinstance(value, int):
        return value
    match = re.search(r"\b(1[89]\d{2}|20\d{2})\b", str(value or ""))
    return int(match.group(1)) if match else None


def _record(source, title, authors, year, doi, venue, abstract, url) -> dict:
    names = []
    for author in authors or []:
        name = _clean_text(author)
        if name:
            names.append(name)
    return {
        "title": _clean_text(title),
        "authors": names,
        "year": _year_from(year),
        "doi": _normalize_doi(doi),
        "venue": _clean_text(venue),
        "abstract": _clean_text(abstract),
        "url": str(url or "").strip(),
        "source": source,
        "verification": "",
    }


def _inverted_abstract(index) -> str:
    """OpenAlex 的 abstract_inverted_index 还原为文本。"""
    if not isinstance(index, dict):
        return ""
    pairs = []
    for word, positions in index.items():
        for position in positions if isinstance(positions, list) else []:
            if isinstance(position, int):
                pairs.append((position, str(word)))
    pairs.sort()
    return " ".join(word for _, word in pairs)


def parse_openalex(payload) -> list:
    records = []
    for item in (payload or {}).get("results") or []:
        authors = [
            ((entry or {}).get("author") or {}).get("display_name")
            for entry in item.get("authorships") or []
        ]
        location = item.get("primary_location") or {}
        venue = (location.get("source") or {}).get("display_name") or ""
        doi = item.get("doi") or ""
        url = doi or item.get("id") or location.get("landing_page_url") or ""
        records.append(_record(
            "openalex", item.get("title") or item.get("display_name"), authors,
            item.get("publication_year"), doi, venue,
            _inverted_abstract(item.get("abstract_inverted_index")), url,
        ))
    return records


def parse_crossref(payload) -> list:
    records = []
    items = ((payload or {}).get("message") or {}).get("items") or []
    for item in items:
        titles = item.get("title") or []
        authors = []
        for author in item.get("author") or []:
            name = author.get("name") or " ".join(
                part for part in (author.get("given"), author.get("family")) if part
            )
            if name:
                authors.append(name)
        issued = ((item.get("issued") or {}).get("date-parts") or [[None]])[0]
        year = issued[0] if issued else None
        container = (item.get("container-title") or [""])[0]
        records.append(_record(
            "crossref", titles[0] if titles else "", authors, year,
            item.get("DOI"), container, item.get("abstract"), item.get("URL"),
        ))
    return records


def parse_semantic_scholar(payload) -> list:
    records = []
    for item in (payload or {}).get("data") or []:
        external = item.get("externalIds") or {}
        doi = external.get("DOI") or ""
        url = item.get("url") or (f"https://doi.org/{doi}" if doi else "")
        records.append(_record(
            "semantic_scholar", item.get("title"),
            [author.get("name") for author in item.get("authors") or []],
            item.get("year"), doi, item.get("venue"), item.get("abstract"), url,
        ))
    return records


def parse_arxiv(xml_text) -> list:
    root = ET.fromstring(xml_text)
    records = []
    for entry in root.findall("atom:entry", _ATOM_NS):
        published = entry.findtext("atom:published", default="", namespaces=_ATOM_NS)
        records.append(_record(
            "arxiv",
            entry.findtext("atom:title", default="", namespaces=_ATOM_NS),
            [node.findtext("atom:name", default="", namespaces=_ATOM_NS)
             for node in entry.findall("atom:author", _ATOM_NS)],
            published[:4] if published else None,
            entry.findtext("arxiv:doi", default="", namespaces=_ATOM_NS),
            entry.findtext("arxiv:journal_ref", default="", namespaces=_ATOM_NS) or "arXiv",
            entry.findtext("atom:summary", default="", namespaces=_ATOM_NS),
            entry.findtext("atom:id", default="", namespaces=_ATOM_NS),
        ))
    return records


def parse_pubmed(esearch, esummary) -> list:
    ids = ((esearch or {}).get("esearchresult") or {}).get("idlist") or []
    result = (esummary or {}).get("result") or {}
    records = []
    for uid in result.get("uids") or ids:
        item = result.get(uid) or {}
        if not item:
            continue
        doi = ""
        for identifier in item.get("articleids") or []:
            if identifier.get("idtype") == "doi":
                doi = identifier.get("value") or ""
                break
        records.append(_record(
            "pubmed", item.get("title"),
            [author.get("name") for author in item.get("authors") or []],
            item.get("pubdate"), doi,
            item.get("fulljournalname") or item.get("source") or "", "",
            f"https://pubmed.ncbi.nlm.nih.gov/{uid}/",
        ))
    return records


def _headers(mailto: str) -> dict:
    agent = f"{USER_AGENT} (mailto:{mailto})" if mailto else USER_AGENT
    return {"User-Agent": agent, "Accept": "application/json, application/atom+xml"}


def _openalex_url(query: str, limit: int, mailto: str) -> str:
    params = {"search": query, "per-page": str(limit)}
    if mailto:
        params["mailto"] = mailto
    return "https://api.openalex.org/works?" + urllib.parse.urlencode(params)


def _crossref_url(query: str, limit: int, mailto: str) -> str:
    params = {"query.bibliographic": query, "rows": str(limit)}
    if mailto:
        params["mailto"] = mailto
    return "https://api.crossref.org/works?" + urllib.parse.urlencode(params)


def _semantic_scholar_url(query: str, limit: int) -> str:
    params = {
        "query": query,
        "limit": str(limit),
        "fields": "title,authors,year,externalIds,venue,abstract,url",
    }
    return "https://api.semanticscholar.org/graph/v1/paper/search?" + urllib.parse.urlencode(params)


def _arxiv_url(query: str, limit: int) -> str:
    term = query.replace('"', " ")
    params = {"search_query": f'all:"{term}"', "start": "0", "max_results": str(limit)}
    return "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(params)


def _pubmed_search_url(query: str, limit: int, mailto: str) -> str:
    params = {"db": "pubmed", "term": query, "retmax": str(limit), "retmode": "json", "tool": "cili"}
    if mailto:
        params["email"] = mailto
    return "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?" + urllib.parse.urlencode(params)


def _pubmed_summary_url(ids, mailto: str) -> str:
    params = {"db": "pubmed", "id": ",".join(ids), "retmode": "json", "tool": "cili"}
    if mailto:
        params["email"] = mailto
    return "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?" + urllib.parse.urlencode(params)


def _fetch_source(source: str, query: str, limit: int, timeout: float, mailto: str) -> list:
    headers = _headers(mailto)
    if source == "openalex":
        return parse_openalex(json.loads(_http_get(_openalex_url(query, limit, mailto), timeout, headers)))
    if source == "crossref":
        return parse_crossref(json.loads(_http_get(_crossref_url(query, limit, mailto), timeout, headers)))
    if source == "semantic_scholar":
        return parse_semantic_scholar(json.loads(_http_get(_semantic_scholar_url(query, limit), timeout, headers)))
    if source == "arxiv":
        return parse_arxiv(_http_get(_arxiv_url(query, limit), timeout, headers))
    if source == "pubmed":
        esearch = json.loads(_http_get(_pubmed_search_url(query, limit, mailto), timeout, headers))
        ids = ((esearch.get("esearchresult") or {}).get("idlist") or [])[:limit]
        if not ids:
            return []
        esummary = json.loads(_http_get(_pubmed_summary_url(ids, mailto), timeout, headers))
        return parse_pubmed(esearch, esummary)
    raise ValueError(f"未知来源：{source}")


def _records_from_fixture(source: str, fixture: dict) -> list:
    if source not in fixture:
        raise ValueError(f"离线 fixture 缺少来源：{source}")
    payload = fixture[source]
    if source == "openalex":
        return parse_openalex(payload)
    if source == "crossref":
        return parse_crossref(payload)
    if source == "semantic_scholar":
        return parse_semantic_scholar(payload)
    if source == "arxiv":
        return parse_arxiv(payload if isinstance(payload, (str, bytes)) else json.dumps(payload))
    if source == "pubmed":
        return parse_pubmed(payload.get("esearch") or {}, payload.get("esummary") or {})
    raise ValueError(f"未知来源：{source}")


def _merge_record(target: dict, incoming: dict) -> None:
    """把 incoming 的信息并入 target：补空、作者多者优先、摘要长者优先。"""
    for field in ("title", "year", "doi", "venue", "url"):
        if not target.get(field) and incoming.get(field):
            target[field] = incoming[field]
    if len(incoming.get("authors") or []) > len(target.get("authors") or []):
        target["authors"] = incoming["authors"]
    if len(incoming.get("abstract") or "") > len(target.get("abstract") or ""):
        target["abstract"] = incoming["abstract"]
    sources = [name for name in (target.get("source") or "").split(";") if name]
    if incoming.get("source") and incoming["source"] not in sources:
        sources.append(incoming["source"])
    target["source"] = ";".join(sources)


def dedupe_records(records) -> list:
    """DOI 优先、否则规范化标题去重；同一文献合并多来源元数据。

    同标题对应多个不同 DOI 时不按标题合并，避免无 DOI 副本被任意归属。
    标题和 DOI 都为空的记录直接丢弃。
    """
    merged = []
    by_doi = {}
    by_title = {}
    for raw in records:
        record = dict(raw)
        record["doi"] = _normalize_doi(record.get("doi"))
        doi = record["doi"]
        title = _title_key(record.get("title"))
        if not doi and not title:
            continue
        index = by_doi.get(doi) if doi else None
        if index is None and title:
            candidates = by_title.get(title) or []
            if len(candidates) == 1:
                candidate = candidates[0]
                existing_doi = merged[candidate].get("doi") or ""
                if not doi or not existing_doi or doi == existing_doi:
                    index = candidate
        if index is not None:
            _merge_record(merged[index], record)
            merged_doi = merged[index].get("doi")
            merged_title = _title_key(merged[index].get("title"))
            if merged_doi:
                by_doi.setdefault(merged_doi, index)
            if merged_title:
                bucket = by_title.setdefault(merged_title, [])
                if index not in bucket:
                    bucket.append(index)
            continue
        merged.append(record)
        index = len(merged) - 1
        if doi:
            by_doi[doi] = index
        if title:
            bucket = by_title.setdefault(title, [])
            if index not in bucket:
                bucket.append(index)
    return merged


def search(queries, sources, limit=20, timeout=20.0, mailto="", fixture=None, pause=0.0):
    """逐 query × source 检索；返回 (去重记录, 错误列表)。"""
    records = []
    errors = []
    for query in queries:
        for source in sources:
            try:
                if fixture is not None:
                    records.extend(_records_from_fixture(source, fixture))
                else:
                    records.extend(_fetch_source(source, query, limit, timeout, mailto))
                    if pause:
                        time.sleep(pause)
            except Exception as exc:  # 网络/解析失败都要可见
                errors.append({
                    "source": source,
                    "query": query,
                    "error": f"{type(exc).__name__}: {exc}",
                })
    return dedupe_records(records), errors


def _title_similarity(left, right) -> float:
    first, second = _title_key(left), _title_key(right)
    if not first or not second:
        return 0.0
    return difflib.SequenceMatcher(None, first, second).ratio()


def verify_record(record: dict, timeout: float, mailto: str) -> str:
    """DOI 存在且 Crossref 标题一致 -> verified；标题不一致 -> mismatch。"""
    doi = _normalize_doi(record.get("doi"))
    if not doi:
        return "unverified"
    url = "https://api.crossref.org/works/" + urllib.parse.quote(doi, safe="/")
    try:
        payload = json.loads(_http_get(url, timeout, _headers(mailto)))
    except Exception:
        return "unverified"
    message = (payload or {}).get("message") or {}
    titles = message.get("title") or []
    if not titles:
        return "unverified"
    return "verified" if _title_similarity(record.get("title"), titles[0]) >= 0.90 else "mismatch"


def verify_records(records: list, limit: int, timeout: float, mailto: str,
                   pause: float = 0.0) -> dict:
    """对前 limit 条做 DOI 存在性/标题复核；limit<=0 表示全部。"""
    summary = {"verified": 0, "mismatch": 0, "unverified": 0}
    for index, record in enumerate(records):
        if limit > 0 and index >= limit:
            record["verification"] = "unverified"
        else:
            record["verification"] = verify_record(record, timeout, mailto)
            if pause:
                time.sleep(pause)
        summary[record["verification"]] += 1
    return summary


def write_json(path, payload) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _csv_safe(value) -> str:
    """防 CSV 公式注入：Excel/WPS 会把 = + - @ 开头的内容当公式执行。"""
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def write_csv(path, records) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig 让 Excel 直接识别中文；列顺序固定，便于粘贴进证据表。
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for record in records:
            row = {field: _csv_safe(record.get(field)) for field in CSV_COLUMNS}
            row["authors"] = _csv_safe("; ".join(record.get("authors") or []))
            row["abstract"] = _csv_safe(" ".join((record.get("abstract") or "").split()))
            writer.writerow({key: "" if value is None else value for key, value in row.items()})


def build_payload(queries, sources, records, errors) -> dict:
    return {
        "queries": list(queries),
        "sources": list(sources),
        "count": len(records),
        "records": records,
        "errors": errors,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="学术文献检索：归一化、去重，输出 JSON/CSV")
    parser.add_argument("--query", action="append", required=True, help="检索词，可重复")
    parser.add_argument("--sources", default=",".join(DEFAULT_SOURCES),
                        help="逗号分隔：openalex,crossref,semantic_scholar,arxiv,pubmed")
    parser.add_argument("--limit", type=int, default=20, help="每个来源每个检索词的最大条数")
    parser.add_argument("--out-json", help="JSON 输出路径")
    parser.add_argument("--out-csv", help="CSV 输出路径")
    parser.add_argument("--offline", help="离线 fixture JSON（按来源提供原始响应）")
    parser.add_argument("--mailto", default="", help="联系邮箱，供 OpenAlex/Crossref/PubMed 礼貌池使用")
    parser.add_argument("--timeout", type=float, default=20.0, help="单次请求超时秒数")
    parser.add_argument("--verify", action="store_true", help="对前 N 条做 DOI→Crossref 标题复核")
    parser.add_argument("--verify-limit", type=int, default=20,
                        help="--verify 时最多复核多少条（0 为全部，默认 20）")
    return parser


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    queries = [query.strip() for query in args.query if query.strip()]
    if not queries:
        parser.error("--query 不能全为空")
    sources = [item.strip() for item in args.sources.split(",") if item.strip()]
    if not sources or any(source not in ALL_SOURCES for source in sources):
        parser.error("--sources 只能是：" + ", ".join(ALL_SOURCES))
    limit = max(1, min(args.limit, 100))
    fixture = None
    if args.offline:
        path = Path(args.offline)
        if not path.is_file():
            parser.error(f"离线 fixture 不存在：{path}")
        try:
            loaded = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            parser.error(f"离线 fixture 读取失败：{exc}")
        fixture = loaded.get("sources", loaded) if isinstance(loaded, dict) else loaded
    records, errors = search(
        queries, sources, limit=limit, timeout=args.timeout,
        mailto=args.mailto, fixture=fixture, pause=POLITE_PAUSE,
    )
    verification = None
    if args.verify and fixture is not None:
        print("警告：--offline 模式跳过 --verify（fixture 不联网）", file=sys.stderr)
    elif args.verify:
        verification = verify_records(
            records, args.verify_limit, args.timeout, args.mailto, pause=POLITE_PAUSE,
        )
    payload = build_payload(queries, sources, records, errors)
    if verification is not None:
        payload["verification"] = verification
    if args.out_json:
        write_json(args.out_json, payload)
    if args.out_csv:
        write_csv(args.out_csv, records)
    if args.out_json or args.out_csv:
        print(f"检索完成：{len(records)} 条记录，{len(errors)} 个错误")
        for error in errors:
            print(f"警告：[{error['source']}] {error['query']} -> {error['error']}")
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())