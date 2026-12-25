"""正文引用审计：正文↔文末条目对应、孤儿引用、未引用断言、claim 审计包。

用法：
    python manuscript_audit.py --manuscript draft.md --refs refs.bib \
        --out-md docs/review/manuscript_audit.md --claims-out docs/review/claim_packet.json

只做确定性的抽取与交叉检查；claim 是否被文献支持，由模型/人读被引文献后判定。
仅标准库；BibTeX 解析复用同目录 citation_check.py。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import citation_check as cc

NUMERIC_RE = re.compile(r"\[(\d+(?:\s*[-,，]\s*\d+)*)\]")
PAREN_RE = re.compile(r"[（(]([^()（）]{1,160}?)[）)]")
NARRATIVE_RE = re.compile(
    r"([A-Z][A-Za-z\-]+|[一-鿿]{2,4})\s*(?:et\s+al\.?|等)?\s*[（(]((?:19|20)\d{2})[）)]"
)
YEAR_RE = re.compile(r"(?:19|20)\d{2}")
NUMBER_RE = re.compile(r"(?<!\d)(\d+(?:\.\d+)?%?)(?!\d)")
EMPIRICAL_RE = re.compile(
    r"表明|显示|发现|证实|证明|显著|大多数|多数|许多|大部分|"
    r"\b(?:shows?|showed|demonstrat\w*|found|reveals?|indicates?|proves?|"
    r"significant|most|many|several|majority)\b",
    re.IGNORECASE,
)


def load_refs(path) -> list[dict]:
    text = Path(path).read_text(encoding="utf-8-sig")
    refs = []
    for index, entry in enumerate(cc.parse_bib_entries(text), start=1):
        if entry["type"] in cc.SKIP_BIB_TYPES:
            continue
        fields = entry["fields"]
        if not fields.get("title") and not fields.get("doi"):
            continue
        authors = cc.split_authors(fields.get("author") or fields.get("editor") or "")
        refs.append({
            "index": index,
            "key": entry["key"] or f"ref{index}",
            "title": cc._clean_text(fields.get("title", "")),
            "authors": authors,
            "surnames": cc.surnames(authors),
            "year": cc.extract_year(fields.get("year") or fields.get("date")),
            "doi": cc.normalize_doi(fields.get("doi", "")),
        })
    return refs


def _expand_numeric(raw: str) -> list[int]:
    numbers = []
    for part in re.split(r"[,，]", raw):
        part = part.strip()
        if "-" in part:
            start, end = part.split("-", 1)
            if start.strip().isdigit() and end.strip().isdigit():
                numbers.extend(range(int(start), int(end) + 1))
        elif part.isdigit():
            numbers.append(int(part))
    return numbers


def _name_key(value: str) -> str:
    value = re.sub(r"\bet\s+al\.?|等|和|&|and", " ", value, flags=re.IGNORECASE)
    value = re.sub(r"[,，.。;；:：]", " ", value)
    parts = [part for part in value.split() if part]
    return cc.normalize_title(parts[0] if parts else value)


def extract_citations(sentence: str) -> list[dict]:
    """返回 [{raw, kind, numbers|name, year}]。"""
    citations = []
    for match in NUMERIC_RE.finditer(sentence):
        citations.append({"raw": match.group(0), "kind": "numeric",
                          "numbers": _expand_numeric(match.group(1))})
    for match in PAREN_RE.finditer(sentence):
        inner = match.group(1)
        for part in re.split(r"[;；]", inner):
            year_match = YEAR_RE.search(part)
            if not year_match:
                continue
            name_part = part[:year_match.start()].strip(" ,，;；")
            if not name_part:
                continue  # 纯 "(2020)" 不是作者-年份引用
            citations.append({
                "raw": f"({part.strip()})", "kind": "author-year",
                "name": _name_key(name_part),
                "year": int(year_match.group(0)),
            })
    for match in NARRATIVE_RE.finditer(sentence):
        citations.append({
            "raw": match.group(0), "kind": "author-year",
            "name": _name_key(match.group(1)), "year": int(match.group(2)),
        })
    # 去重（同一句里的同一引用）
    seen, unique = set(), []
    for citation in citations:
        key = (citation["kind"], citation.get("name"), citation.get("year"),
               tuple(citation.get("numbers") or []))
        if key not in seen:
            seen.add(key)
            unique.append(citation)
    return unique


def resolve_citations(citations: list[dict], refs: list[dict]):
    matched, missing, ambiguous = [], [], []
    for citation in citations:
        if citation["kind"] == "numeric":
            found = [ref for ref in refs if ref["index"] in citation["numbers"]]
            if not found:
                missing.append({"citation": citation["raw"], "reason": "编号不在参考文献表中"})
            else:
                matched.extend(found)
            continue
        name = citation["name"]
        found = [
            ref for ref in refs
            if citation["year"] == ref["year"] and name in ref["surnames"]
        ]
        if not found:
            missing.append({"citation": citation["raw"], "reason": "作者/年份不在参考文献表中"})
        elif len(found) > 1:
            ambiguous.append({"citation": citation["raw"],
                              "candidates": [ref["key"] for ref in found]})
            matched.extend(found)
        else:
            matched.append(found[0])
    # 去重
    unique = []
    seen = set()
    for ref in matched:
        if ref["key"] not in seen:
            seen.add(ref["key"])
            unique.append(ref)
    return unique, missing, ambiguous


def split_sentences(text: str) -> list[str]:
    text = re.sub(r"(?m)^#{1,6}\s.*$", "", text)  # 去掉标题行
    text = re.sub(r"\s+", " ", text)
    # 英文句号后只在上层大写、数字或 [n] 前切分；不切 "et al. (2020)"。
    parts = re.split(r"(?<=[。！？!?；;])\s+|(?<=\.)\s+(?=[A-Z0-9\[])", text)
    return [part.strip() for part in parts if part.strip()]


def uncited_assertions(sentences: list[str]) -> list[str]:
    flagged = []
    for sentence in sentences:
        if extract_citations(sentence):
            continue
        numbers = [
            value for value in NUMBER_RE.findall(sentence)
            if not (len(value) == 4 and value.isdigit() and 1900 <= int(value) <= 2099)
        ]
        if numbers or EMPIRICAL_RE.search(sentence):
            flagged.append(sentence)
    return flagged


def build_report(manuscript: str, refs: list[dict], sentences: list[str],
                 cited: list[dict], missing: list[dict], ambiguous: list[dict],
                 uncited: list[str], claims: list[dict]) -> str:
    cited_keys = {ref["key"] for ref in cited}
    orphans = [ref for ref in refs if ref["key"] not in cited_keys]
    lines = [
        "# 正文引用审计",
        "",
        f"- 参考文献：{len(refs)} 条",
        f"- 正文句子（约）：{len(sentences)}",
        f"- 已匹配引用：{len(cited)} 条",
        f"- 缺失引用：{len(missing)} 条",
        f"- 歧义引用：{len(ambiguous)} 条",
        f"- 未被引用的条目：{len(orphans)} 条",
        f"- 疑似未引用断言：{len(uncited)} 条",
        "",
        "## 缺失引用",
        "",
    ]
    if missing:
        lines += [f"- {item['citation']}：{item['reason']}" for item in missing]
    else:
        lines.append("- 无")
    lines += ["", "## 歧义引用", ""]
    if ambiguous:
        lines += [f"- {item['citation']}：候选 {', '.join(item['candidates'])}"
                  for item in ambiguous]
    else:
        lines.append("- 无")
    lines += ["", "## 未被正文引用的条目", ""]
    if orphans:
        lines += [f"- [{ref['key']}] {ref['title']}" for ref in orphans]
    else:
        lines.append("- 无")
    lines += ["", "## 疑似未引用断言", "",
              "含数字/百分比或实证动词、且句内没有引用标记；需要人工确认是否应补引用。", ""]
    if uncited:
        lines += [f"- {sentence}" for sentence in uncited]
    else:
        lines.append("- 无")
    lines += ["", "## Claim 审计包", "",
              "每条给出句子与所引文献；阅读被引文献后填 `SUPPORTED` / `PARTIAL` / "
              "`NOT_SUPPORTED` / `UNCLEAR`，并写证据位置。", "",
              "| # | 句子 | 引用 | 判定 | 证据 |", "|---|---|---|---|---|"]
    for index, claim in enumerate(claims, start=1):
        keys = ", ".join(ref["key"] for ref in claim["refs"])
        lines.append(f"| {index} | {claim['sentence'][:120]} | {keys} | 待判定 |  |")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="正文引用审计与 claim 审计包")
    parser.add_argument("--manuscript", required=True, help="Markdown/文本稿件")
    parser.add_argument("--refs", required=True, help=".bib 参考文献")
    parser.add_argument("--out-md", help="Markdown 报告路径；省略时打印")
    parser.add_argument("--out-json", help="JSON 报告路径")
    parser.add_argument("--claims-out", help="claim 审计包 JSON 路径")
    args = parser.parse_args(argv)
    try:
        text = Path(args.manuscript).read_text(encoding="utf-8-sig")
        refs = load_refs(args.refs)
    except OSError as exc:
        parser.error(f"读取失败：{exc}")

    sentences = split_sentences(text)
    cited, missing, ambiguous = [], [], []
    claims = []
    for sentence in sentences:
        citations = extract_citations(sentence)
        if not citations:
            continue
        matched, sentence_missing, sentence_ambiguous = resolve_citations(citations, refs)
        cited.extend(matched)
        missing.extend(sentence_missing)
        ambiguous.extend(sentence_ambiguous)
        if matched:
            claims.append({"sentence": sentence, "refs": matched})
        elif sentence_missing:
            claims.append({"sentence": sentence, "refs": []})

    unique_cited = []
    seen = set()
    for ref in cited:
        if ref["key"] not in seen:
            seen.add(ref["key"])
            unique_cited.append(ref)

    uncited = uncited_assertions(sentences)
    report = build_report(text, refs, sentences, unique_cited, missing,
                          ambiguous, uncited, claims)

    if args.out_md:
        out = Path(args.out_md)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(report, encoding="utf-8")
    else:
        print(report, end="")
    payload = {
        "refs": refs,
        "sentences": len(sentences),
        "cited": unique_cited,
        "missing": missing,
        "ambiguous": ambiguous,
        "orphans": [ref for ref in refs if ref["key"] not in {r["key"] for r in unique_cited}],
        "uncited_assertions": uncited,
        "claims": claims,
    }
    if args.out_json:
        out = Path(args.out_json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
    if args.claims_out:
        out = Path(args.claims_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(claims, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
    if not refs:
        print("警告：参考文献为空", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())