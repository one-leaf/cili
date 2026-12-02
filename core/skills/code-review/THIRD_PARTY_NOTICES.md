# Third-party notices — code-review skill

This directory contains reference guides from
https://github.com/awesome-skills/code-review-skill, Copyright (c) 2025
awesome-skills, licensed under the MIT License (see `LICENSE`).

Vendored at commit `4850184dfd7765ea7b3c5c4e9b6cf8e0815ee7cb` (2026-09-08).
The upstream MIT license applies to the vendored reference files. cili's
original content (including the `skill.md` entry point) remains Copyright
(c) 2026 OneLeaf under the cili project's MIT license (see the repository
root `LICENSE`).

The following upstream files were copied into `references/`:

- `reference/*.md`
- `reference/cross-cutting/*.md`

The cili project integrated the vendored material on 2026-12-02:

- Kept cili's own `skill.md` entry point, rewritten to keep cili's P0–P3
  workflow, review-only rule, and false-positive checks, while adding the
  upstream review techniques, scope exclusions, and language/cross-cutting
  indexes.
- Adjusted reference paths to the cili skill layout (`references/...`).
- Applied the code-example corrections proposed in upstream PR #33
  (https://github.com/awesome-skills/code-review-skill/pull/33), which was
  not merged upstream at vendoring time. The corrections cover `c.md`,
  `performance-review-guide.md`, `react.md`, `svelte.md`, `typescript.md`,
  `vue.md`, and `zig.md`.
- Adapted the upstream quick checklist into `references/review-checklist.md`
  (P0–P3 wording, cili phase references, removed duplicate severity tables).

The upstream README, website files, `.hive/` notes, and `scripts/` are not
included. The upstream `assets/` files are not copied verbatim; the quick
checklist was adapted into `references/review-checklist.md` as noted above.

## MIT License

Copyright (c) 2025 awesome-skills

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.