# Verification worker brief

Fill the `{{...}}` fields and pass this file (or its rendered text) as the task
to one `worker`. Use one worker for the whole mechanical pass; never split the
figure across workers.

## Task

Mechanically verify and repair the anatomy figure in `{{PROJECT}}`.

Read first:

- `{{SKILL}}/skill.md`
- `{{SKILL}}/references/quick.md`
- `{{SKILL}}/references/verify.md` — the "Audit", "Line ends" and "Common
  faults and fixes" sections

`{{SKILL}}` is the anatomy skill directory; `{{PROJECT}}` is the figure project
directory (the one containing `build.js`). `{{NAME}}` is the output base name;
`{{POSE_CONTROL}}` is how to reach the apart pose (a key or drive actions);
`{{ZOOM_REGION}}` and `{{SHEET_ACTIONS}}` are the close-up region and the
motion-sheet actions.

## Allowed changes

- Fix audit failures by moving or resizing parts, rerouting pipes and cables,
  adding the small support hardware a failure requires (bracket, stud, pad,
  clamp), recording missing shapes, and gapping a pipe at its collar.
- Fix line ends with the kit helpers.
- Build and capture; write all output under `{{PROJECT}}/shots/verify-`.

## Forbidden

- Redesign the object, add or remove major parts, or change its dimensions,
  palette, tone assignment, camera, card copy or motion concept.
- Silence the audit with `allow`, `crowd` or `cover` unless the pair or item
  was inspected at 8×; list every excuse and why.
- Modify files outside `{{PROJECT}}`.

## Loop

1. `cd "{{PROJECT}}"`
2. `python "{{SKILL}}/scripts/build.py" build.js {{NAME}}-dark.html --audit`
3. Fix all audit failures in one edit pass; rebuild. Repeat until `audit passed`.
4. `python "{{SKILL}}/scripts/build.py" build.js {{NAME}}-light.html --theme light --audit`
5. `python "{{SKILL}}/scripts/lines.py" {{NAME}}-dark.html --out shots/verify-lines-dark.png`
   and the same for light. Fix until `line ends: 0`.
6. Capture and read each shot once:
   - desktop: `python "{{SKILL}}/scripts/capture.py" {{NAME}}-dark.html --out shots/verify-desktop.png --width 1280`
   - phone: `python "{{SKILL}}/scripts/capture.py" {{NAME}}-dark.html --out shots/verify-phone.png --width 390`
   - apart / exploded: `{{POSE_CONTROL}}`, then `python "{{SKILL}}/scripts/capture.py" {{NAME}}-dark.html --out shots/verify-apart.png`
   - light theme: `python "{{SKILL}}/scripts/capture.py" {{NAME}}-light.html --out shots/verify-light.png`
   - one 4× close-up: `python "{{SKILL}}/scripts/capture.py" {{NAME}}-dark.html --out shots/verify-close.png --zoom {{ZOOM_REGION}}`
   - motion: `python "{{SKILL}}/scripts/drive.py" {{NAME}}-dark.html --actions {{SHEET_ACTIONS}}` with a `sheet` action, if the figure moves
7. Report.

## Report

```
status: done | blocked
audit: passed | failed N
lines: 0 | N
changed:
- <file>: <one line per logical change>
excused:
- <audit line> — inspected at 8×, reason
shots: <paths>
unresolved:
- <what and why>
master should look at:
- <1–3 regions or views>
```

## Stop

Stop when the audit is 0 and line ends are 0 on both themes. If a failure needs
a design decision — changing the object, a part's meaning, the composition or
the motion — report it instead of forcing it.