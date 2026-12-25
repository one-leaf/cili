# 论文写作的附加模式

这些模式都由**主代理在本技能内直接执行**：需要多视角时，主代理按角色段落逐遍审阅，不另建 agent 提示文件，也不通过 agent 路径注入。

| 模式 | 何时用 | 做法 | 产出 |
|---|---|---|---|
| `plan` / Socratic | 只有想法，没有清晰问题 | 用问题拆解研究问题、贡献、证据、风险；每轮只推进一个决策 | `docs/paper/plan.md` |
| `outline-only` | 只要提纲，不写正文 | 按 `references/structure.md` 选结构；每节写目的/主张/证据/引用缺口/字数 | `docs/paper/outline.md` |
| `abstract-only` | 只要摘要 | 中英文独立写作；结构：目的→方法→结果→结论 | `docs/paper/abstract.md`（模板 `templates/bilingual_abstract.md`） |
| `revision-coach` | 收到导师/审稿意见 | 拆条、分级、给修改计划；逐条写回应 | `docs/paper/review/revision-plan.md` + 回复信 |
| `format-convert` | 要换引用样式/导出格式 | 先用 `citation-check` 的 `citation_format.py` 生成目标样式；再交 `word`/`pdf` 排版 | 目标格式文件 |
| `citation-audit` | 投稿前查引用 | 调 `citation-check` 的 `citation_check.py` 查存在性；`manuscript_audit.py` 查正文对应/未引用断言/claim 包 | 审计报告 |
| `disclosure` | 需要 AI/经费/数据/伦理声明 | 按 `templates/declarations.md` 和 `templates/ai_disclosure.md` 填；对照 `references/submission_checklist.md` | 声明段落 |
| `rebuttal-audit` | 已有回复信，检查是否覆盖意见 | 逐条对照意见、回复、修改位置；标 `addressed/partial/missing` | 覆盖表 + 缺口 |
| `pre-submission-review` | 投稿前自审 | 按 `templates/pre_submission_review.md` 的四个身份逐遍审阅，再综合 | 问题表 + 预审结论 |

## 多视角预审的执行方式

1. 读稿件和 `references/structure.md`、`references/writing_quality.md`。
2. 依次以四个身份审阅：
   - 方法学审稿人；
   - 领域与贡献审稿人；
   - 结构与表达审稿人；
   - 反方质疑者。
3. 每遍只收集该身份的问题，带严重度、稿件位置、证据、建议。
4. 合并去重，输出问题表；给 `ready` / `minor revision` / `major revision`。
5. 明确写“这是投稿前自审，不是期刊审稿”。

边界：

- 不编造数据、引用或审稿意见。
- 不判断学术不端；只列证据交人工处理。
- 不声称“已通过同行评审”或“保证录用”。

## 与其他技能的交接

- 文献检索/综述：`literature-review`。
- 引用存在性/格式/正文审计：`citation-check`。
- 排版与图表：`word` / `pdf` / `powerpoint` / `tikz` / `diagram-design` / `mermaid`。
- 稿件解析：`file-parsing` / `pdf`。
- 长任务分段：`agent` 委派 worker；worker 看不到本技能，任务里要写全约束。