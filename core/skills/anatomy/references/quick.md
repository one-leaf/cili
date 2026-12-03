# Quick card

Read this first for API shapes and audit fixes. The look is in `craft.md`, the
checks in `verify.md`; open either only for the section you need.

## 1. build.js skeleton

```js
import * as k from "@kit/iso-kit.mjs";
import * as G from "@kit/lathe.mjs";
import { tubePieces, tubeSvg } from "@kit/tube.mjs";
import * as A from "@kit/audit.mjs";
import { page } from "@skill/build-support.mjs";

const LIVE = `/* live page code; runs after the kit is inlined */`;

export async function build({ theme = "dark" } = {}) {
  const VW = 900, VH = 620;
  const P = k.fitProjection([...], VW, VH, { pad: 24, azimuth: 45, elevation: 30 });

  const items = [];
  const add = (name, piece, svg, shapes, at, bias = 0) =>
    items.push({ name, piece, svg, shapes, at, bias });

  // add("base.plate", "base", k.solidSvg(paths, { tone: "mid" }),
  //     [A.slab(plan, z, h, { name: "base.plate" })], [cx, cy, z]);

  // Replace with real ids / springs / lift heights when the figure comes apart.
  const ORDER = [], SPRING = {}, LIFT = {};

  const R = A.recorder(P, { order: ORDER, spring: SPRING });
  for (const item of items) {
    R.put({ ...item, move: [0, 0, LIFT[item.piece] || 0],
            key: k.depthOf(item.at, P) + item.bias });
  }
  A.settle(R, P);
  const body = [...R.items].sort((a, b) => a.key - b.key)
    .map((item) => `<g data-piece="${item.piece}">${item.svg}</g>`).join("");

  const html = await page({ title: "…", theme, body, live: LIVE });
  const result = A.audit(R, P);
  return { html, audit: { failures: A.failures(result), report: A.report(result) } };
}
```

`ORDER` / `SPRING` / `LIFT` are only needed when the figure comes apart; without `order`, every explode check reduces to the rest pose.

## 2. Camera and units

- World units ≈ final-drawing px; x/y on the floor, z up.
- `fitProjection(points, width, height, { pad, headroom, azimuth = 45, elevation = 30 })`; pass `boxCorners(plan, z0, z1)` of every extreme plus the tallest tip.
- `iso(p, P)`, `depthOf(p, P)` (larger = nearer), `screenRise(h, P)`, `towardViewer(P)`.
- Azimuth 45° by default; elevation up to 44° for open interiors.

## 3. Solids

| Call | Use |
|---|---|
| `slabOf(plan, z, h, P, steps = 8, bevel = 0)` | rounded box; steps 2–4 small, 8–10 large |
| `cylinder(cx, cy, r, z, h, P, steps = 32, bevel = 0)` | post, foot, knob, puck |
| `extrude(ring, z, h, P, { convex = true, bevel })` | any floor outline |
| `insetPlan(plan, by)`, `corners(plan, inset)`, `boxCorners(plan, z0, z1)` | plans and extents |
| `solidSvg(paths, { tone, crease, halo, lit, inner })` | paint one solid; put seams in `inner` |
| `lineSvg(d, { tone, free })` | lines; `free: true` only for text rules / needle tails |
| `onTop`, `lineOnTop`, `planOutline`, `ring`, `segment`, `rise` | lines on faces |
| `sideSeam(plan, z, P, steps)`, `sideArc(cx, cy, r, z, P)` | seams on boxes / cylinders |
| `knurl`, `topTicks`, `sideTicks`, `radialTicks`, `coil` | parts library |

Tones: `lo` base, `mid` structure, `hi` subject, exactly one `lit` accent. Never per-face colours.

## 4. Round parts

- `G.frameAlong(o, a)` / `G.frameOf(o, a, u, v)`; `G.solidOf(profile, F, P)`; `G.disc(s0, s1, r, F, P)`; `G.lathe(meridian, F, P, opts)`; `G.sphereOf(c, r, P)`; `G.rodOut(F, from, to, r, P)`.
- A meridian is `[s, r]`; mark smooth knots `[s, r, 1]`.
- Curved bodies bigger than a fitting: analytic `r(s)` + `smooth: { slope }`; long bodies cut with `G.bandsOf` and `sidesOf`.

## 5. Pipes and cables

```js
for (const piece of tubePieces(route, r, P, { maxLength: 18, gaps })) {
  R.put({ name: `${name}@${piece.from.toFixed(1)}`, piece, at: piece.mid,
          svg: tubeSvg(piece),
          shapes: [A.tube(piece.points, piece.radii, { name })] });
}
R.route(name, route, r, { piece, gaps });   // terminals, folds, crowding, loose ends
```

- Each chunk is drawn at its own depth (`piece.mid`); its item shape is for depth order.
- `R.route` records the run for the tube checks; do not also record the same run as a solid.
- A collar, clamp, band or valve wider than the pipe: `gaps: [[at - t/2, at + t/2]]`.
- End every route on a real port; apart, each end needs a mount that moves with it.
- `fillet(points, radius, { P, tube })` before `tubePieces`.

## 6. Page and card

- `page({ title, theme, body, live, webgl, width })` from `build-support.mjs`; returns standalone HTML.
- `k.plateHtml({ fig, title, hint, readout, keys, caption, body })`; `k.figureSvg({ width, height, label, body })`.
- The readout element carries `data-readout`; live code writes to it.

## 7. Audit

```js
const R = A.recorder(P, { order: ORDER, spring: SPRING });
R.put({ name, piece, at, bias, svg,
        shapes: [R.solid(A.slab(plan, z, h, { name }))] });
A.settle(R, P);
const result = A.audit(R, P);
return { html, audit: { failures: A.failures(result), report: A.report(result) } };
```

Shape constructors: `A.slab`, `A.extruded`, `A.cylinder`, `A.box`, `A.solid(F, profile, { radius })`, `A.disc(F, s0, s1, r)`, `A.lathe(F, meridian)`, `A.tube(points, radius)`, `A.slide(F, from, to, r)`.

Record what you draw; `meta.name` is what the report prints. `A.failures()` returns an integer. `audit: null` only when nothing is recorded.

| Report line | Fix |
|---|---|
| `through / close A × B` | reroute with ≥ 1.5 radii; gap the pipe at collars |
| `clearance apart` | change that assembly's explode vector |
| `terminals` | end on the surface along its normal; boss ≥ flange; saddle on curved hosts |
| `loose ends` | make the end touch something that moves with it; `free` only if it really comes off |
| `support: loose / hanging / sunk` | add the bracket, stud or plate; rim on surface; `seated` pad only against its host |
| `order / cycle` | let `A.settle` set keys; gap pipes at collars; split bands at rings; remove the interlock |
| `self-overlap` | leave the port through an elbow; longer straight leg; bend in a viewer-facing plane |
| `screen folds` | route the leg sideways on screen before the turn |
| `wobble` | analytic `r(s)` + `smooth: { slope }` |
| `saddles off their host apart` | the pad belongs to the host's assembly |
| `stand-in shapes` | record the true shape (use `A.slide` for rods) |
| `crowding` | cross on straights, not on bends or ends; excuse only at 8× |
| `items with no shape` | record it where you draw it |

## 8. Commands

```sh
SKILL="<...>/core/skills/anatomy"
cd "<project dir>"
python "$SKILL/scripts/build.py" build.js fig.html --audit
python "$SKILL/scripts/build.py" build.js fig-light.html --theme light --audit
python "$SKILL/scripts/capture.py" fig.html --out shots/desk.png --width 1280
python "$SKILL/scripts/capture.py" fig.html --out shots/phone.png --width 390
python "$SKILL/scripts/capture.py" fig.html --out shots/joint.png --zoom 200,80,220,170
python "$SKILL/scripts/drive.py" fig.html --actions steps.json
python "$SKILL/scripts/lines.py" fig.html --out shots/lines.png
python "$SKILL/scripts/print.py" fig.html fig-a4.pdf --paper A4
```

`build.py --json` prints one machine-readable line. `--browser PATH` or `CHROME_PATH` overrides the browser.