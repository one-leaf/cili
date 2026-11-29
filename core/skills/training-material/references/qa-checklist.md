# Training material self-check

Run through this after generation. Do not just tick boxes — the mind map must actually go through `qa_training.py` and its screenshots must be looked at.

## Mind map (single-file HTML)

**Script checks (qa_training.py)**

- [ ] `report.json` has `ok: true` and an empty `blockers`
- [ ] No node title/subtitle over the limit (a blocker means shorten or split the node)
- [ ] Every node has a detail page; `detail_pages` equals 1 + branches + leaves
- [ ] No external http(s) resources, no leftover template slots
- [ ] No node text overflows its box in the browser check

**Manual spot check (screenshots)**

- [ ] `map.png`: three columns aligned, branches vertically centered, no diagonal jumps, leaves stay inside their branch
- [ ] 2–3 `page-*.png`: Chinese renders correctly, cards don't overlap, reminder tones are right
- [ ] Root and branch nodes also have overview detail pages
- [ ] The bottom baseline bar appears only when `scope_note` is set

**Content check**

- [ ] Every point in the source material has a node; nothing missing
- [ ] Every leaf has a subtitle (one-line conclusion)
- [ ] No `X 节·` prefix in subtitles; arrows use the compact `→`
- [ ] No modules the user didn't ask for (quiz, training objectives, action list, …)
- [ ] Numbers, rules, and processes all come from the source material; nothing invented

## Training kit

- [ ] Every chapter supports at least one training objective
- [ ] Chapter durations add up to the total (±5 minutes)
- [ ] Beginner material has no unexplained jargon
- [ ] The quiz covers every chapter; question mix and difficulty follow `course-design.md`
- [ ] Every question has an answer and explanation; distractors are not obviously absurd
- [ ] Trainings over 40 minutes include at least 2 interaction/practice segments

## Delivery

- [ ] Consistent file names: `<topic>-脑图.html`, `<topic>-大纲.md`, etc.
- [ ] Deliver all files at once with a one-line self-check summary
- [ ] Legal, medical, or safety content carries "请以最新官方文件为准，建议专业人士审核"
