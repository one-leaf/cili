---
name: 结构图解
description: 用可运转的机器、仪器或建筑结构等轴测图解解释概念：多零件实体、四档面色、painter's order、卡片边框、实时读数、平缓交互动效；支持 SVG 与 WebGL 效果层。覆盖机械结构（台架、仪表、机柜、发动机）与建筑结构（剖视房屋、厂房、装置）。Use when 用户说"结构图解 / 等轴测图 / 立体结构图 / 机械结构 / 机器原理图 / 建筑剖视 / 剖面图 / 拆解图 / 爆炸图 / 技术插图 / isometric diagram"。不用于软件/系统架构、流程类、数据类图表（用 diagram-design）；不用于随手草图（用 Mermaid）；不用于论文 LaTeX 配图（用 TikZ）；不支持可旋转 3D 模式。
roles: [master, worker]
license: MIT
---

# 结构图解（Anatomy）

Deliver **one standalone HTML page** whose figure explains an idea as a real
physical object: a machine on a bench, a cutaway house, a test rig. The object
is built from many small precise parts, drawn isometrically, framed by a card,
and moved with calm eased interaction. Every number the figure shows comes
from the same model that moves its parts.

The skill covers mechanical structures (rigs, instruments, cabinets, engines)
and architectural structures (cutaway houses, workshops, plants).

## Size tiers

- **Figure**: one mechanism, 40–80 parts, at most one WebGL layer. Build it
  without asking.
- **Hero**: 80–150 parts, several WebGL layers. Say what it will contain, then
  build it.
- **Epic**: a whole building, plant or vehicle. Do not start without the user
  choosing it; propose a Hero alternative first.

## Files

| Path | Purpose |
|---|---|
| `kit/iso-kit.mjs` | Camera, solids, parts, SVG renderer, card/page builders, CSS |
| `kit/lathe.mjs` | Round parts along any axis, fillets, rod-out-of-gland |
| `kit/tube.mjs` | Pipes and cables split into depth-sortable chunks |
| `kit/audit.mjs` | Geometry recorder, depth settling and the audit gates |
| `kit/gl.mjs`, `kit/gl-shared.mjs` | WebGL layers registered to the isometric camera |
| `blank.html` | Build host page; creates the import map from `?base=` |
| `build-support.mjs` | Browser helper: `page()`, `kitScript()`, `glScript()` |
| `examples/*.html` | Ready-made references; open the closest one first |
| `references/quick.md` | One-page API card; read before the long references |
| `references/verify-worker.md` | Brief for the mechanical verification worker |
| `references/*.md` | Long-form references (craft, kit, motion, verify, WebGL, walkthrough) |

The kit is served by cili at `/api/assets/skills/anatomy/`. `build.py`
opens `blank.html` under that origin, so `@kit/` and `@skill/` imports work
without Node.

## Build pipeline

The figure itself is written by you as a **browser ES module**, `build.js`.
Python only drives the browser, saves the output and prints reports.

```bash
python scripts/build.py build.js figure.html --audit
python scripts/build.py build.js figure-light.html --theme light --audit
python scripts/capture.py figure.html --out shots/desk.png --width 1280
python scripts/drive.py figure.html '[["wait",1200],["move",".iso-stage",0.6,0.5],["shot","shots/hover.png"]]'
python scripts/lines.py figure.html --out shots/lines.png
python scripts/print.py figure.html figure-a4.pdf --paper A4
```

`build.py` exits non-zero when the build throws or the audit has failures.
If it reports `cili Web 服务未运行`, start cili first; assets are never read
from `file://`.

**Where files go.** Put the figure project (`build.js`, sources, `shots/`) in
`docs/diagrams/<slug>/` — never at the workspace root. The final standalone
HTML is the deliverable: write it to `docs/diagrams/<name>.html` (create the
directory if needed).

## build.js contract

```js
import * as k from "@kit/iso-kit.mjs";
import * as A from "@kit/audit.mjs";
import { page } from "@skill/build-support.mjs";

const LIVE = `/* page interaction code, runs after the kit is inlined */`;

export async function build({ theme = "dark" } = {}) {
  // 1. geometry, the same way the examples do it
  // 2. record shapes, settle depth, assemble SVG
  A.settle(R, P);
  const html = await page({ title: "Dial indicator", theme, body, live: LIVE });
  const result = A.audit(R, P);
  return { html, audit: { failures: A.failures(result), report: A.report(result) } };
}
```

`build.js` may import `@kit/...` and `@skill/...`. Keep it a single module;
local relative imports are not served.

The `audit` key is required. Return `audit: null` for a figure that records no
geometry (a simple one-part scene); otherwise return
`{ failures: A.failures(result), report: A.report(result) }`. A missing key
fails the build, so a typo can never silently disable the gate.

## Workflow

1. **Size it.** Pick Figure / Hero / Epic before any geometry.
2. **Truth first.** Collect real dimensions, counts and thresholds. Write a
   small pure model when the motion has a rule; every readout must be true.
3. **Invent the object.** One sentence: what moves, and what that motion
   means. Never copy a reference image; take its finish, not its object.
4. **Parts list.** At least 40 parts, grouped: base, structure, mechanism,
   controls, subject. Every part sits on another part; the subject is the one
   `lit` part.
5. **Plan the world.** World units ≈ final-drawing pixels; x/y on the floor,
   z up. Camera azimuth 45° by default, elevation 30° (up to 44° for open
   interiors). Fit with `fitProjection`.
6. **Build geometry once.** Use kit helpers (`slabOf`, `cylinder`, `extrude`,
   `topTicks`, `knurl`, `coil`, `radialTicks`); round parts from `lathe.mjs`,
   pipes from `tube.mjs`. Moving parts are built once at rest and translated.
7. **Paint back to front.** Sort with `depthOf`; split wrapping parts into
   back and front halves. Record shapes into `A.recorder`, call `A.settle`,
   end with the audit. Never fake a shape to silence the audit.
8. **Frame it.** Card `Fig n` + title, hint + live readout, legend and caption
   below. Keep words out of the drawing except one tiny engraved label.
9. **Make it live.** Time-based easing or springs, idle tour, pointer and
   keyboard response, offscreen pause, still frame under reduced motion.
   Update attributes instead of re-rendering.
10. **Verify like a critic.** Run the mechanical pass — audit, line ends,
    standard shots — yourself or through one verification worker
    (`references/verify-worker.md`). Then do the final look yourself:
    desktop, phone (390), both themes, apart, hover/motion and one 4×
    close-up. Read each final PNG once.

## Loop discipline

- **Batch.** Collect every audit failure and every shot issue, fix them in
  one edit pass, then build once. One patch per build wastes a full context
  round.
- **Audit before pixels.** Do not capture while the audit fails; fix the
  geometry from the report first.
- **Sheet, not singles.** During iteration use `drive.py` `sheet` (or a 2×2
  contact sheet); capture a single view only at a phase gate.
- **Read each shot once.** After a fix, capture a new file instead of
  re-reading the old one.
- **Edit, don't patch.** Use `edit` with exact anchors; a Python patch script
  that misses the old string costs a whole round.
- **Stop at the gate.** Audit 0 + line ends 0 + the final visual pass in
  `references/verify.md` is the finish line; do not keep polishing past it.

## Craft rules (short form)

- Tones: `lo` base, `mid` structure, `hi` subject, exactly one `lit` accent.
  Let the kit quantize face tones; never set per-face colors.
- Solids with edges. No wireframes, dashed hidden lines or floating labels.
- Painter's order is geometry, not a style: every overlap is settled by
  `A.settle`, never by hand-tuned keys.
- Pipes and cables: real ports at both ends, legs along the structure,
  crossings on straights, collars gapping the pipe.
- Calm motion only. No idle spin, no pops; reduced motion gets a still frame.
- Monochrome unless colour itself is the subject.

## Verification

- Geometry audit: `build.py --audit` must end `audit passed`, every failing
  line at 0.
- Line ends: `lines.py` must print `line ends: 0`.
- Shots: desktop 1280, phone 390, light and dark, hover and exploded states.
- Shader work: contact sheet across transitions; nothing pops, and the
  light-theme ink follows the light monotonically.

### Delegation boundary

- The master owns the design: model, palette, composition, motion and the
  final visual judgment.
- One worker may run the mechanical loop: build, audit, line ends, standard
  shots, and objective fixes (clearance, terminals, support, depth order,
  line ends). It must not redesign the object or change its parts,
  dimensions, palette or motion.
- Give it `references/verify-worker.md`, filled in with the project path and
  the figure's pose control. Use one worker for the whole pass; never split
  parts across workers. A simple one-part scene is cheaper to check yourself.
- The master reviews the worker's diff and then personally reads the final
  desktop, phone, light, apart, hover/motion and one 4× close-up. That last
  look is never delegated.

## References

| File | Read it for |
|---|---|
| `references/quick.md` | The API card: skeleton, call shapes, audit fixes |
| `references/verify-worker.md` | The mechanical verification worker's brief |
| `references/craft.md` | The look in depth: parts vocabulary, tones, painter's order |
| `references/kit.md` | The kit API, section by section |
| `references/motion.md` | Easing, springs, idle tours, reduced motion |
| `references/verify.md` | Screenshots, line ends, close-ups, shader checks |
| `references/webgl.md` | Shader layers inside the drawing |
| `references/walkthrough.md` | A small figure from concept to verified page |

The reference text is upstream anatomy, adapted to the Python drivers; the
commands above are the ones to run.

## Limits

- No 3D turning mode, no React output, no gallery publishing.
- Not a chart library: no bars, axes or data plots. Use `diagram-design` for
  software/system architecture, process and data charts.
- Not for people, maps or abstract labelled boxes.
- Slow on purpose: a Figure is roughly an hour, a Hero 2–4 hours.
