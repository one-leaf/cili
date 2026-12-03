# Third-party notices — anatomy skill

This directory contains the anatomy skill from
https://github.com/wheresryan22/anatomy, Copyright (c) 2026 Ryan, licensed
under the MIT License (see `LICENSE`).

Vendored at commit `1482e8469b0a9e0d8cc18ea2740a01423d29ae80` (2026-12-03).

The upstream MIT license applies to the vendored files. cili's original
content (including `skill.md`, `blank.html`, `build-support.mjs` and the
`scripts/*.py` drivers) is Copyright (c) 2026 OneLeaf under the cili
project's MIT license (see the repository root `LICENSE`).

## Vendored files

- `kit/` — `iso-kit.mjs`, `iso.css`, `lathe.mjs`, `tube.mjs`, `audit.mjs`,
  `gl.mjs`, `gl-shared.mjs` (unmodified).
- `references/` — `craft.md`, `kit.md`, `motion.md`, `verify.md`, `webgl.md`,
  `walkthrough.md` (text adapted: command names point at the Python drivers;
  3D, React and gallery-publishing sections are not included).
- `examples/` — `dial-indicator.html`, `raptor-engine.html` (generated output
  samples, unmodified).
- `scripts/js/line-ends.mjs` — the upstream line-end checker (unmodified).

## cili adaptations

- Chinese frontmatter and routing description; skill renamed 结构图解.
- Build, capture, drive, line-check and print drivers are Python scripts
  (`scripts/*.py`) driven through Playwright instead of Node. No Node.js
  runtime is required.
- The 3D turn mode, React components, evaluation suite, publishing to the
  upstream community gallery, and node:test files are not included.
- The kit is loaded through cili's read-only static asset mount
  (`/api/assets/skills/anatomy/...`) so the vendored code stays byte-identical
  and easy to diff against upstream.
