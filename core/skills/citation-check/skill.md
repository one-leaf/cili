---
name: 引用核查
description: 核查参考文献是否真实存在：解析 DOI / 标题 / 作者 / 年份，查询 Crossref、OpenAlex、arXiv、PubMed，输出 FOUND / NOT_FOUND / MISMATCH / UNVERIFIABLE 报告；另支持引用格式转换（APA/GB/T/IEEE/Chicago/Vancouver）、正文引用↔条目审计、未引用断言与 claim 审计。不做查重、不判断观点对错。Use when 用户说"查参考文献 / 核对引用 / DOI 对不对 / 引用是不是真的 / 参考文献核查 / 核对文献 / 格式转换 / 正文审计 / claim 审计 / citation check / reference check"。
roles: [master]
---

# 引用核查

Base directory for this skill: `$SKILL_DIR`

逐条确认参考文献“是否真实存在、元数据是否对得上”。它不判断观点对错，也不做查重。

## 定位与边界

**能做**：

- 解析 `.bib`、`.csv`、Markdown / 文本参考文献列表。
- 用 DOI 或“标题 + 第一作者 + 年份”查询 Crossref、OpenAlex、arXiv、PubMed。
- 比对标题、作者姓氏、年份、venue，给出四种状态和差异说明。
- 输出 Markdown 报告 + JSON，供作者、审稿人或导师复核。

**不做**：

- **不是查重**：文字重复率用学校指定的知网、Turnitin 等；本技能只看引用是否存在。
- **不判断观点**：一条引用真实存在，不代表它支持论文里的主张；观点核查用 `research` 或人工阅读。
- **不覆盖全部数据库**：CNKI、万方、Google Scholar 不在脚本数据源内；中文文献、书籍、无 DOI 文献常只能标 `UNVERIFIABLE`。
- **不自动删改**：`NOT_FOUND` 不等于“假引用”，可能是元数据错误或数据源未覆盖；必须交用户确认。

## 输入格式

| 格式 | 要求 | 示例 |
|---|---|---|
| `.bib` | 支持 `@article` / `@book` / `@inproceedings` 等常见条目；读 `title`、`author`、`year`、`doi`、`journal` / `booktitle` | `paper/references.bib` |
| `.csv` | 列名大小写不敏感：`title`、`authors`、`year`、`doi`、`venue` | `paper/references.csv` |
| `.md` / `.txt` | 每行一条；有 DOI 时优先提取 DOI，否则把整行当标题 | 参考文献列表 |

## 运行

```text
python(action="execute_file",
       script_file="$SKILL_DIR/scripts/citation_check.py",
       args="--input paper/references.bib --out-md paper/review/citation_report.md --out-json paper/review/citation_report.json --mailto 你的邮箱")
```

常用参数：

- `--mailto`：填真实邮箱，进入 Crossref / OpenAlex / PubMed 的礼貌池；不填也能跑。
- 脚本默认每个数据源之间暂停 0.2 秒，避免批量核查触发限速。
- `--timeout`：单请求超时秒数，默认 20。
- `--max-results`：每个来源最多取几条候选，默认 5，上限 100。
- `--sources`：逗号分隔，默认 `crossref,openalex,arxiv,pubmed`；网络慢时先只查 `crossref,openalex`。
- `--offset` / `--max-items`：分批核查；大表（>30 条）建议拆分，或用 `run_in_background=true` 执行。
- `--offline <fixture.json>`：完全离线，用 fixture 里的记录做匹配；适合复现实验与测试。
- `--strict`：有 `NOT_FOUND` 或 `MISMATCH` 时退出码 1，适合脚本化检查。

输入与输出路径限定在当前工作区内；报告建议写 `paper/review/` 或 `review/`。

不加 `--out-md` 时报告打印到 stdout；不加 `--out-json` 时不写 JSON。

## 格式初稿

```text
python(action="execute_file",
       script_file="$SKILL_DIR/scripts/citation_format.py",
       args="--input paper/references.bib --style apa7 --out paper/references_formatted.md")
```

支持 `apa7` / `gb7714` / `ieee` / `chicago` / `vancouver`。这是**格式化初稿 + 缺字段检查**，不是完整样式引擎；学校/期刊模板优先。输出末尾会列缺 title/year/venue 等警告。

## 正文审计

```text
python(action="execute_file",
       script_file="$SKILL_DIR/scripts/manuscript_audit.py",
       args="--manuscript paper/draft.md --refs paper/references.bib --out-md paper/review/manuscript_audit.md --claims-out paper/review/claim_packet.json")
```

检查：

- 正文引用 ↔ 文末条目：缺失引用、未被引用的孤儿条目、歧义匹配。
- 疑似未引用断言：含数字/百分比或实证动词、但句内没有引用标记的句子。
- Claim 审计包：每个“句子 + 所引文献”一条，供模型/人阅读被引文献后填 `SUPPORTED` / `PARTIAL` / `NOT_SUPPORTED` / `UNCLEAR`。

判定规则见 `$SKILL_DIR/references/claim_audit.md`。脚本只做抽取和交叉检查，不自动判定“这句话是否被文献支持”。

## 四种状态

| 状态 | 含义 | 建议动作 |
|---|---|---|
| `FOUND` | 数据源命中，DOI / 标题 / 作者 / 年份未发现冲突 | 保留；仍建议抽查关键文献原文 |
| `MISMATCH` | 找到相近条目，但 DOI、标题、作者或年份有冲突 | 按报告修正元数据；无法判断时交用户 |
| `NOT_FOUND` | 所有可用数据源都没有结果 | 不删；确认是否元数据错误、书籍、中文文献或数据源未覆盖 |
| `UNVERIFIABLE` | 网络 / 数据源不可用，或输入信息不足 | 不等于“不存在”；稍后重试或人工核对 |

## 处理规则

1. 先看 `MISMATCH`：通常是 DOI 抄错、年份差两年及以上、作者姓氏拼写错误，按报告修正。
2. `NOT_FOUND` 不要直接删条目；先检查标题是否抄错、是否是书籍 / 中文文献 / 工作论文，再决定补 DOI 或人工确认。
3. `UNVERIFIABLE` 不要写成“假引用”；在交付说明里列出，等网络恢复或人工核对。
4. 报告只作为证据，不替用户做学术判断；疑似编造引用要指出疑点，由作者或导师处理。
5. 核查通过后，把报告路径写进论文交付说明；修改过元数据的条目要重跑一次。

## 与其他技能的交接

- 写论文时由 `academic-writing` 在定稿前调用；报告放在 `paper/review/`。
- 做文献综述时由 `literature-review` 在综合完成后调用；报告放在 `review/`。
- 审稿或导师复核时，报告可作为附件；抽查可疑引用是主要用法。
- 需要阅读 PDF 全文时用 `file-parsing` / `pdf`；需要 Word / PDF 报告排版时用 `word` / `pdf`。

## 失败处理

- 全部来源网络失败：报告全部 `UNVERIFIABLE`，不要当成 `NOT_FOUND`；建议稍后重试或改用 `--offline`。
- 中文文献大量 `UNVERIFIABLE`：说明数据源覆盖限制，建议用户提供 DOI 或人工核对。
- 标题太短或太通用：匹配容易误判；补作者 / 年份 / venue，或改用 DOI。
- fixture 格式错误：按 `references/sources.md` 的格式修正，或让脚本报错后重写。

## 参考

- `$SKILL_DIR/references/matching_rules.md`：DOI / 标题 / 作者 / 年份的匹配与阈值。
- `$SKILL_DIR/references/sources.md`：四个数据源的覆盖、查询方式与 fixture 格式。
- `$SKILL_DIR/references/limitations.md`：覆盖盲区、误判来源与使用边界。
- `$SKILL_DIR/references/claim_audit.md`：正文引用审计与 claim 判定规则。