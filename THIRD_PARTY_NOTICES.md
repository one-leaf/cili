# 第三方组件与许可声明

本项目（Cili Agent）基于 [MIT License](LICENSE) 开源。仓库内嵌以下第三方组件，
版权归各作者所有，按各自协议使用；本文件汇总其归属与许可条款。

## Online-Markdown-Editor

- 位置：`web/static/md-live/`（修改版内核）、`web/static/md-live-editor.js`（工具条图标）
- 协议：Apache License 2.0
- 归属与修改说明：`web/static/md-live/NOTICE`（许可全文见 `web/static/md-live/LICENSE`）
- 上游：https://github.com/AntlerPotato/Online-Markdown-Editor

## KaTeX 0.16.22

- 位置：`web/static/libs/katex/`、`core/skills/courseware/assets/katex/`
- 协议：MIT — 版权与许可全文见各目录下的 `LICENSE`

## marked 9.1.6

- 位置：`web/static/libs/marked.min.js`
- 协议：MIT — Copyright (c) 2011-2023, Christopher Jeffrey
- 许可全文：见文末「MIT License」

## mermaid 11.17.2

- 位置：`web/static/libs/mermaid.min.js`
- 协议：MIT — Copyright (c) 2014 - 2026 Knut Sveidqvist
- 许可全文：见文末「MIT License」

## CodeMirror 6

- 位置：`web/static/libs/codemirror6.bundle.min.js`（CodeMirror 6 及语言包，自建打包）
- 协议：MIT — Copyright (C) 2018-2021 by Marijn Haverbeke <marijn@haverbeke.berlin> and others
- 许可全文：见文末「MIT License」

## DOMPurify 3.0.6

- 位置：`web/static/libs/purify.min.js`
- 协议：Apache License 2.0 或 Mozilla Public License 2.0（双许可，见文件头）
- Apache 2.0 全文见 `web/static/libs/mathjax/LICENSE`

## highlight.js 11.9.0

- 位置：`web/static/libs/highlight.min.js`
- 协议：BSD-3-Clause — 许可全文如下：

```
BSD 3-Clause License

Copyright (c) 2006, Ivan Sagalaev.
All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

* Redistributions of source code must retain the above copyright notice, this
  list of conditions and the following disclaimer.

* Redistributions in binary form must reproduce the above copyright notice,
  this list of conditions and the following disclaimer in the documentation
  and/or other materials provided with the distribution.

* Neither the name of the copyright holder nor the names of its
  contributors may be used to endorse or promote products derived from
  this software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```

## MathJax 3.2.2

- 位置：`web/static/libs/mathjax/`
- 协议：Apache License 2.0 — 许可全文见 `web/static/libs/mathjax/LICENSE`

## PDF.js 6.4.299

- 位置：`web/static/libs/pdfjs/`
- 协议：Apache License 2.0 — Copyright 2024 Mozilla Foundation，许可全文见 `web/static/libs/pdfjs/LICENSE`（JBIG2 解码器单独许可见 `web/static/libs/pdfjs/web/wasm/LICENSE_JBIG2`）

## MIT License（适用于 marked、mermaid、CodeMirror）

```
MIT License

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
```

（各组件对应的版权行见上文各自条目；上述许可全文适用于所列版权持有人。）
