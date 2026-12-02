# 数据源

## Crossref

- 覆盖：期刊论文、会议论文、书籍章节、部分数据集；DOI 元数据最权威。
- 查询：
  - 有 DOI：`/works/{doi}`。
  - 无 DOI：`/works?query.bibliographic=<标题 作者 年份>&rows=N`。
- 礼貌池：建议带 `mailto`；不要高频请求。
- 适合：英文期刊、会议论文、有 DOI 的文献。

## OpenAlex

- 覆盖：跨学科文献、作者、机构、引用关系；对预印本和开放获取覆盖较好。
- 查询：
  - 有 DOI：`/works/doi:{doi}`。
  - 无 DOI：`/works?search=<标题 作者 年份>&per-page=N`。
- 摘要字段是 `abstract_inverted_index`，脚本会还原成文本。
- 适合：找英文文献、补作者与年份、看引用关系。

## arXiv

- 覆盖：物理、数学、计算机、统计、生物等预印本。
- 查询：`/api/query?search_query=ti:"<标题>"`，返回 Atom XML。
- 注意：预印本不是正式发表版；年份与 venue 可能和期刊版不同。
- 适合：计算机 / 理工科预印本、最新工作。

## PubMed

- 覆盖：生物医学文献。
- 查询：`esearch.fcgi` 拿 PMID，再 `esummary.fcgi` 拿元数据。
- 有 DOI 时优先用 `{doi}[doi]`；否则用 `"<title>"[Title]`。
- 适合：医学、生命科学、公共卫生。

## 不覆盖

- CNKI、万方、维普：没有公开 API，脚本不做程序化抓取；中文文献请用户导出题录或提供 DOI。
- Google Scholar：没有稳定公开 API，且抓取违反其条款。
- 出版社全文库：脚本只查元数据，不下载全文。
- 书籍、标准、政府报告：常无 DOI，可能只能人工核对。

## 离线 fixture 格式

`--offline` 接受三种 JSON：

```json
{"records": [
  {"source": "crossref", "title": "...", "doi": "10.1000/x",
   "authors": ["Smith, Jane"], "year": 2020, "venue": "J"}
]}
```

```json
[
  {"source": "openalex", "title": "...", "doi": "10.1000/x", "authors": ["Jane Smith"], "year": 2020}
]
```

```json
{"crossref": [{"title": "...", "doi": "10.1000/x"}],
 "openalex": [{"title": "...", "doi": "10.1000/x"}]}
```

fixture 里的记录会直接作为候选，不再联网。适合复现实验、离线演示和单元测试。