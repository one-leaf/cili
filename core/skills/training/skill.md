---
name: 培训材料生成
description: 把培训主题或业务素材做成培训材料：单文件 HTML 互动脑图，或成套材料（课程大纲、讲师手册、学员讲义、考核题）。也适用于把制度文件、操作说明、系统上线材料改写成员工能看懂的培训材料。Use when the user mentions 培训材料、培训课件、互动脑图、穿透式脑图、培训方案、课程大纲、讲师手册、学员讲义、培训PPT、培训考题、新员工培训、岗位培训、系统上线培训、业务培训、制度宣贯。
roles: [master, worker]
---

# Training Material Builder

Base directory for this skill: `$SKILL_DIR`

Builds training material for internal corporate training. Two forms:

- **Interactive mind map** (single-file HTML): one map for the big picture; clicking a node drills into its detail page. This is the default.
- **Training kit** (Markdown): course outline + instructor manual + learner handout + quiz. Office files are delegated to the matching skills.

**The model writes only plan JSON or Markdown. SVG layout, detail pages, and formatting are owned by scripts.**

## Fixed contract (mind map)

- Template: `business-v1` (the only one; Cili palette — warm neutral surfaces with steel-blue and sand accents, no heavy shadows). Never change it.
- Language: Chinese; audience: trainees.
- Structure: 1 root + 2–5 branches, ≤6 leaves per branch; the three-column layout is computed by the script.
- Node widths are fixed: root name ≤14 chars, branch name ≤6, leaf name ≤8; subtitles ≤14/16.
  Longer text overflows the node — the renderer can only truncate it and QA blocks it, so split nodes instead of cramming.
- Every leaf needs a subtitle (a one-line conclusion) so the map reads without drilling in.
- Flow subtitles use the compact arrow `合同→订单→入库→结算`: no spaces around it, no `X 节·` prefix.
- **Do not write HTML/CSS/SVG/coordinates**; do not supply colors, font sizes, or positions.
  Do not hand-edit the generated HTML either — change the plan and re-render.
- No external images or links.
- Stay faithful to the source material: structure and wording only; never invent rules, numbers, or processes.

## Before you start

1. Read the workspace `AGENTS.md`: confirm the category (learning project / daily office / research / blank) and the output directory.
2. Pick the entry point:
   - **HTML / mind map / drill-down / business material** → mind map flow.
   - **Outline / PPT / instructor manual / handout / quiz** → training kit flow.
   - **Both** → mind map first, then derive the kit from it so the content stays single-sourced.
3. Ask for missing facts in one go (at most 4 questions): audience (role/background), goal or source material, duration and format, target format and whether a template is provided. The audience is always trainees — don't ask. If the user says "just give me a first draft", generate without asking.

## Mind map flow

1. Shape the structure: root = training topic; branches = business modules; leaves = the smallest units that can be taught on their own (≤6 per branch).
2. Write `<output dir>/脑图.plan.json` strictly per `references/training-plan.md`.
3. Render:
   ```text
   python(action="execute_file",
          script_file="$SKILL_DIR/scripts/render_mindmap.py",
          args="<plan> <output dir>/<topic>-脑图.html")
   ```
   Script arguments are split on spaces; keep paths free of spaces.
4. QA:
   ```text
   python(action="execute_file",
          script_file="$SKILL_DIR/scripts/qa_training.py",
          args="--plan <plan> --html <out.html> --out .cili/tmp/training/<slug>")
   ```
   Read `report.json`; on blockers, fix the plan and re-render, at most 3 rounds.
   Use `read` on `.cili/tmp/training/<slug>/map.png` and 2–3 `page-*.png`.
   If the report says Playwright is unavailable, it only holds static checks — open the HTML yourself once.
5. Deliver: `send_user_file(paths=["<output dir>/<topic>-脑图.html"], note="…")`; explain the interaction in one sentence (click a node to drill in, ESC to go back).

## Training kit flow

Follow `references/course-design.md`:

1. Write the course outline first: chapters + duration + per-chapter objectives; durations must add up to the total.
2. Then write the instructor manual, learner handout, and quiz.
3. Default to Markdown under `<output dir>/`; generate files only when the user asks for them.
4. For .pptx / .docx / .xlsx, use the `powerpoint` / `word` / `excel` skills; convert to PDF with the `office2pdf` tool.
5. When the user provides a template file, inherit its styles instead of overriding them with defaults.

## Output directories (by workspace category)

| Category | Training directory |
|---|---|
| Learning project | `学习资料/培训/<topic>/` |
| Daily office | `培训/YYYY-MM-DD-topic/` |
| Research | `输出/YYYY-MM-DD-topic/` |
| Blank/default | `培训/YYYY-MM-DD-topic/` |

- File names: `<topic>-脑图.html`, `<topic>-大纲.md`, `<topic>-讲师手册.md`, `<topic>-讲义.md`, `<topic>-考核题.md`.
- Scratch files go to `.cili/tmp/training/<slug>/`.

## References

- Plan JSON contract and text limits: `references/training-plan.md`
- Kit structure and quiz rules: `references/course-design.md`
- Self-check checklist: `references/qa-checklist.md`

## Failure handling

- Plan validation fails: fix the plan at the field path reported by `render_mindmap.py`.
- HTML and plan disagree: re-render from the plan; never hand-edit HTML.
- QA blocker: shorten text, split nodes, or add detail, then re-run; at most 3 rounds, then report honestly.
- Thin source material: ask the user or mark it "需业务方确认" on the page; never invent numbers or policies.
- Legal, medical, or safety content: add "请以最新官方文件为准，建议专业人士审核" to the page.
