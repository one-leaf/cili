# Training kit design guide

Read this before writing an outline, instructor manual, learner handout, or quiz. For the interactive mind map see `training-plan.md`.

## 1. Course design

1. **Analyze**: who the learners are, what they lack, what they must be able to do afterwards.
2. **Design**: break the training goal into chapter goals; every chapter supports at least one overall goal.
3. **Develop**: produce the outline, instructor manual, handout, and quiz with the templates below.
4. **Implement**: reserve interaction, practice, and Q&A in the material.
5. **Evaluate**: close the loop with a quiz and an action checklist.

## 2. Structure and timing

Three-part structure at any duration:

| Segment | Share | Content |
|---|---|---|
| Opening | 10% | icebreaker/question, training goals, agenda |
| Body | 70% | knowledge chapters, lecture alternating with interaction (at least 1 interaction per 20 minutes) |
| Closing | 20% | recap, quiz, Q&A, action checklist |

- One chapter ≤30 minutes; split longer ones.
- Chapter durations must add up to the total, within ±5 minutes.
- Trainings longer than 40 minutes need at least 2 practice/interaction segments.

## 3. Course outline

One line per chapter: chapter name, duration, chapter objective (start with a behavior verb: state/list/operate/distinguish/complete).

```
## 课程大纲
- 培训对象：……
- 培训目标：培训后学员能……
- 总时长：X 小时

| 章节 | 时长 | 章节目标 |
|---|---|---|
| 第 1 章 系统总览 | 20 分钟 | 说出系统三大模块与数据流向 |
```

## 4. PPT page types

One information point per page: cover / objectives / agenda / concept / example / comparison (right vs wrong) / practice / summary / Q&A.

- 3–5 bullets per page, ≤20 chars each.
- Put the talk track in the speaker notes, not on the slide.
- For a real .pptx, use the `powerpoint` skill and feed it the page list above.

## 5. Instructor manual (per chapter)

```
## 第 N 章 章节名（时长 X 分钟）
### 讲解要点
- ……
### 互动设计
- 提问："……"（预计回答方向：……）
### 常见学员疑问
- Q：…… A：……
### 时间提示
- 0–X 分钟讲概念；X–Y 分钟做练习
```

## 6. Learner handout (per chapter)

```
## 第 N 章 章节名
### 核心知识点
- 概念：一句话解释
### 课后练习
- ……
### 行动清单
- 培训后 1 周内要做的 1–3 件事
```

## 7. Quiz design

**Volume** (default for a 2-hour training): 5 single-choice, 2 multiple-choice, 3 true/false, 1 short answer. For every hour added or removed, scale the count by ±50%.

**Difficulty gradient**:

- Recall 40%: concepts, numbers, process steps
- Comprehension 40%: true/false, distinguishing confusable points
- Application 20%: scenario cases where learners pick the right action

**Rules**:

- Every question has an answer and a one-line explanation; short answers get up to 3 scoring points.
- Distractors must reproduce real learner misconceptions — never obviously absurd options.
- Cover every chapter; the chapter with the largest time share gets at least 1/3 of the questions.

## 8. Language and difficulty

- Beginners: explain each term in one sentence the first time it appears; prefer analogies and everyday examples.
- Experienced learners: go straight to the points; add case discussion and common-mistake analysis.
- Address learners as "你" and the trainer as "讲师"; keep the tone concise and directive.

## 9. Export

| Target | How |
|---|---|
| Markdown (default) | write directly under `<output dir>/` |
| Word | `word` skill (python-docx); outline → chapters → sections hierarchy |
| PowerPoint | `powerpoint` skill (python-pptx); follow the page list in §4 |
| Excel (quiz bank / lists) | `excel` skill (openpyxl); one row per question: type/stem/options/answer/explanation/difficulty |
| PDF | generate .docx/.pptx first, then convert with the `office2pdf` tool |

**Template inheritance**: when the user provides a .docx/.xlsx/.pptx template, open it with the matching skill and fill it in place; preserve headers, footers, logos, fonts, colors, and layouts. Never override a template with the skill's default styling.

**Content consistency**: multi-format exports use the generated material as the single source; never write each format from scratch.
