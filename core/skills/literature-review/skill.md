---
name: 文献综述
description: 围绕研究问题做学术文献检索、去重筛选、证据提取与主题综合，输出可追溯的综述初稿、检索日志和证据表；覆盖本科毕业论文文献综述章、开题报告"国内外研究现状"、大创/挑战杯文献部分，以及研究生与项目综述。literature review, evidence synthesis, research gap, literature search. Use when 用户说"文献综述 / 文献回顾 / 研究现状 / 文献检索 / 系统综述 / 证据表 / 找研究空白 / 检索结果核验"。只做学术文献综合；通用事实核查用调研，单篇论文写作与投稿用论文写作。
roles: [master]
---

# 文献综述

Base directory for this skill: `$SKILL_DIR`

把“找几篇文章凑一段研究现状”变成可追溯的流程：先定问题与边界，再检索、去重、筛选、提取证据，最后按主题综合。综述里的每个判断都要能回到具体文献。

## 适用与边界

适用：

- 本科毕业论文的文献综述章；开题报告的“国内外研究现状”。
- 大创、挑战杯、课程论文的文献部分。
- 研究生开题、项目立项、技术调研中的学术文献综述。

不适用与不做：

- **通用事实核查**（产品参数、政策原文、新闻真伪）用 `research`；本技能只处理学术文献。
- **单篇论文的完整初稿、投稿信、回复审稿意见**用 `academic-writing`。
- **CNKI / 万方不做程序化抓取**：只接受用户导出的题录文件，或让用户在浏览器检索后提供结果。脚本不绕过登录、不抓取付费全文。
- **不承诺检索穷尽**：公开 API 有覆盖盲区，中文数据库、非英文文献、灰色文献都可能缺失。
- **筛选与精读仍需人**：脚本只做检索、归一化和去重；纳入/排除边界、质量判断、观点归纳由用户确认。
- 不替代 `citation-check`：引用是否存在、元数据是否对得上交它核查。

## 模式

| 模式 | 适用 | 做法 |
|---|---|---|
| `quick` | 课程论文、快速了解领域 | 1–2 轮检索，20–30 条，主题小结 |
| `full` | 毕业论文、开题、项目综述 | 多轮检索，50–100 条，证据表 + 完整综述 |
| `evidence-table` | 已有文献池，只需结构化 | 跳过综合，产出证据表 |
| `prisma-informed` | 需要说明筛选过程 | 在 `full` 基础上记录计数与排除原因 |

模式不写进脚本参数，由对话决定流程深度；默认从 `quick` 开始，用户要求完整综述再升级。

## 工作流

### 1. 问题与范围（ask_user 确认）

先读工作区 `AGENTS.md`，确认输出目录与写作语言。然后用 `ask_user` 一次问清：

- 综述场景：毕业论文章 / 开题报告 / 大创 / 课程论文 / 项目综述；目标字数与截止时间。
- 研究问题：一句话说明“综述要回答什么”，避免只给一个大主题。
- 范围：时间跨度、语言（中文/英文/两者）、文献类型（期刊/会议/学位论文/预印本）、地域或行业限制。
- 纳入与排除标准：例如“2015 年后”“实证研究优先”“排除纯综述”等。
- 已有材料：导师给的文献、之前下载的 PDF、必须引用的作者。

不确定的项写成“待定”，不要替用户拍板。把结果写入 `docs/review/search_log.md`。

### 2. 检索式

按 `$SKILL_DIR/references/search_strategies.md` 拆概念块：核心概念 × 同义词 × 英文对应词 × 缩写。为每个数据源准备 1–3 条检索式，记录布尔逻辑与限定条件。

- 中文库（CNKI / 万方）只在浏览器或用户导出中使用，不作为脚本来源。
- 英文库优先 OpenAlex、Crossref；需要预印本加 arXiv；需要医学文献加 PubMed；需要引用关系加 Semantic Scholar。
- 检索式先宽后窄；记录每轮命中的变化，避免只报最终数字。

### 3. 检索（脚本）

```text
python "$SKILL_DIR/scripts/literature_search.py" --query 研究主题 --query 同义词 --sources openalex,crossref,semantic_scholar,arxiv,pubmed --limit 50 --out-json docs/review/search_results.json --out-csv docs/review/search_results.csv --mailto 你的邮箱
```

- `--query` 可重复；每个 query 会在每个来源各查一次。
- `--sources` 默认 `openalex,crossref`；按需增加。`--limit` 为单来源单词条上限（脚本封顶 100）。
- `--mailto` 用于 OpenAlex / Crossref / PubMed 的礼貌池，建议填真实邮箱。
- 脚本默认每个请求间隔 0.2 秒；批量检索时不要并行猛打。
- `--verify` 对前 N 条做 DOI→Crossref 标题复核；`--verify-limit` 默认 20。
- `--offline docs/review/fixture.json` 用于复现实验：fixture 按来源保存原始响应，格式见脚本头部说明。
- 输入与输出路径限定在当前工作区内；大批量 PDF/检索结果交 `chunked-processing`。
- 网络失败会写进 JSON 的 `errors` 并在命令行告警；不要把它当成“没搜到”。失败的来源要在检索日志里注明。

注意：cili 的 `python` 工具按空白切分 `args`，检索词含空格时拆成多个 `--query`，或用连字符等无空格写法；中文检索词可直接写。

### 4. 去重与筛选（用户确认）

脚本按 DOI 优先、否则规范化标题去重，并合并多来源元数据。下一步由人做：

1. 按标题/摘要初筛，标 `include` / `exclude` / `maybe`，排除要写原因（主题不符、非实证、无法获取全文等）。
2. 边界案例交给用户确认，不要静默纳入或排除。
3. 把筛选计数、排除原因补进 `docs/review/search_log.md`；需要过程透明时按 `$SKILL_DIR/references/prisma_informed.md` 记录。
4. 需要全文时按用户提供的 PDF 用 `file-parsing` 读取；大量 PDF 交 `chunked-processing` 分块阅读。本技能不下载付费全文。

### 5. 证据表

按 `$SKILL_DIR/references/evidence_table.md` 建 `docs/review/evidence_table.csv`。脚本输出的 CSV 已含标题、作者、年份、DOI、期刊、摘要、链接、来源；人工补充研究问题、方法、样本、主要发现、局限、与综述问题的关系、质量备注。

- 一行一篇；空值写“未报告”，不要留空让人猜。
- 发现优先写作者原话的概括，并标页码/章节；不要把摘要当结论。
- 质量评级只用高/中/低 + 理由，不假装做正式偏倚评估。
- 需要复杂格式、筛选表或图表时交 `excel`；CSV 只作为轻量交换格式。

### 6. 主题综合

按 `$SKILL_DIR/references/synthesis.md` 写 `docs/review/review.md`：

1. 按主题分节，不按“一篇一段”罗列。
2. 每节写清共识、分歧、方法差异；分歧要解释来源（样本、测量、年代、情境）。
3. 研究空白从证据缺口推出来：没研究的人群/情境、方法局限、互相矛盾的结论。
4. 每个判断带引用；不确定的写“证据有限”，不写“大量研究表明”却没有出处。
5. 开头交代检索范围与纳入标准，结尾给未来研究方向。

本科场景的结构建议：

- 毕业论文文献综述章：概念界定 → 国内外研究脉络 → 主要主题（2–4 个）→ 研究述评与空白 → 本研究切入点。
- 开题报告“国内外研究现状”：国外研究 → 国内研究 → 对比与差距 → 空白与本课题价值。
- 大创/挑战杯：问题背景 → 已有方案与效果 → 不足 → 本项目要解决的点。

### 7. 引用核查

调用 `citation-check` 核查 `docs/review/review.md` 和证据表中的所有引用。`NOT_FOUND` / `MISMATCH` / `UNVERIFIABLE` 的条目要么修正，要么在交付说明里列出，不要留编造引用。

### 8. 交付

- 用 `send_user_file` 交付 `docs/review/review.md`、`docs/review/evidence_table.csv`、`docs/review/search_log.md`；需要 Word/PDF 排版时交 `word` / `pdf`。
- 回复中说明：检索了哪些库、时间范围、纳入多少篇、主要局限、未核实项。
- 交付前自检：每个主张有引用或标“待补”；没有把摘要当全文结论；没有把相关性写成因果。

## 输出目录

默认在工作区下建 `docs/review/`：

```text
docs/review/
  search_log.md          检索式、来源、计数、排除原因
  search_results.json    脚本原始输出（records + errors）
  search_results.csv     给 Excel / 证据表用的扁平表
  evidence_table.csv     人工补充后的证据表
  review.md              综述初稿
```

同日多主题用 `docs/review/YYYY-MM-DD-主题/`。

## 失败处理

- 某来源全部失败：保留其他来源结果，在日志与 `errors` 中说明；建议用户稍后重试或改用浏览器检索。
- 命中过少：放宽同义词、去掉过窄限定、加英文检索式，或让用户提供已有文献做滚雪球。
- 命中过多：加时间/类型/语言限定，先看高被引与综述，再向前后追溯。
- 中文文献不足：明确告知覆盖限制，请用户导出 CNKI/万方题录或提供 PDF，不要伪造中文文献。
- 证据不足以下结论：把该节改成“证据有限/存在争议”，并列出需要补检索的方向。

## 参考

- `$SKILL_DIR/references/search_strategies.md`：概念拆解、布尔检索、来源选择、检索日志。
- `$SKILL_DIR/references/evidence_table.md`：证据表字段、提取规则、质量备注。
- `$SKILL_DIR/references/synthesis.md`：主题综合、共识/分歧/空白、写作模式与自检。
- `$SKILL_DIR/references/prisma_informed.md`：简版筛选计数与报告方式（不做双盲筛选）。