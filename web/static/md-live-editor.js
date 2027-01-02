// md-live-editor.js —— 预览面板的 Markdown 实时编辑器控制器。
// 把 md-live/ 下的实时编辑内核（Online-Markdown-Editor 的 live.js/editor.js/markdown.js）
// 挂进预览面板：点块就地编辑 Markdown，离开块重新渲染；带选区格式工具条，
// 不带斜杠菜单、块菜单、大纲等外围 UI。
// 工具条的 SVG 图标取自 Online-Markdown-Editor 的 index.html（Apache-2.0）。
(function () {
    'use strict';

    // 局部字体：在线 Markdown 编辑器用了 Outfit / Noto Sans SC / JetBrains Mono；
    // 本机没装时用系统字体回退，不额外拉外部字体。

    function normalizeNewlines(value) {
        return String(value || '').replace(/\r\n?/g, '\n');
    }

    // 代码类块里不做行内格式
    const PLAIN_KINDS = new Set(['code', 'html', 'def', 'hr']);
    // data-command（与内核 beforeCommand 同名）→ toggleInline 的格式名
    const INLINE_COMMANDS = {
        bold: 'bold',
        italic: 'italic',
        strike: 'strike',
        highlight: 'highlight',
        'inline-code': 'code',
        'inline-math': 'math',
    };
    const SEL_BUTTONS = [
        ['bold', '加粗', '<path d="M6 12h9a4 4 0 0 1 0 8H7a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1h7a4 4 0 0 1 0 8"/>'],
        ['italic', '斜体', '<path d="M19 4h-9"/><path d="M14 20H5"/><path d="M15 4 9 20"/>'],
        ['strike', '删除线', '<path d="M16 4H9a3 3 0 0 0-2.83 4"/><path d="M14 12a4 4 0 0 1 0 8H6"/><path d="M4 12h16"/>'],
        ['highlight', '高亮', '<path d="m9 11-6 6v3h9l3-3"/><path d="m22 12-4.6 4.6a2 2 0 0 1-2.8 0l-5.2-5.2a2 2 0 0 1 0-2.8L14 4"/>'],
        ['inline-code', '行内代码', '<path d="m16 18 6-6-6-6"/><path d="m8 6-6 6 6 6"/>'],
        ['inline-math', '行内公式', '<path d="M18 7V5a1 1 0 0 0-1-1H6.5a.5.5 0 0 0-.4.8l4.5 6a2 2 0 0 1 0 2.4l-4.5 6a.5.5 0 0 0 .4.8H17a1 1 0 0 0 1-1v-2"/>'],
        ['clear-format', '清除格式', '<path d="m7 21-4.3-4.3c-1-1-1-2.5 0-3.4l9.6-9.6c1-1 2.5-1 3.4 0l5.6 5.6c1 1 1 2.5 0 3.4L13 21"/><path d="M22 21H7"/><path d="m5 11 9 9"/>'],
    ];
    const clamp = (v, min, max) => Math.min(max, Math.max(min, v));

    function create({ container, content, workspace, baseDir, onChange, onToast, onScroll }) {
        const MDE = window.MDE;
        // 统一 LF：实时编辑内核按 \n 切块；CRLF 文件保存时写回 LF 之外的内容会错位
        content = normalizeNewlines(content);
        const root = document.createElement('div');
        root.className = 'md-live-root';
        root.innerHTML = '<div class="code-editor md-live-source"><div class="code-backdrop"></div>'
            + '<textarea class="code-input" spellcheck="false" autocapitalize="off" autocomplete="off" aria-label="Markdown 源文本"></textarea></div>'
            + '<div class="live-scroll" role="region" aria-label="Markdown 实时编辑" tabindex="0">'
            + '<article class="markdown-preview live-doc" data-placeholder="点击段落开始编辑"></article></div>';
        container.appendChild(root);
        const scroller = root.querySelector('.live-scroll');
        const liveDoc = root.querySelector('.live-doc');
        const textarea = root.querySelector('textarea');
        const backdrop = root.querySelector('.code-backdrop');

        const ws = encodeURIComponent(workspace || '');
        const isRelative = (url) => url && !/^[a-z][a-z0-9+.-]*:/i.test(url) && !url.startsWith('/') && !url.startsWith('#');
        const resolveRel = (rel) => {
            const parts = baseDir ? baseDir.split('/') : [];
            for (const seg of rel.split('/')) {
                if (!seg || seg === '.') continue;
                if (seg === '..') { if (parts.length) parts.pop(); continue; }
                parts.push(seg);
            }
            return parts.join('/');
        };
        // 文档里的相对路径：图片走文件服务，链接走查看页（与 file-view.html 一致）
        const rewrite = (href, image) => {
            // 已有的 /api/… 地址保持原样（与旧的 renderMarkdownWithLinks 一致）
            if (!isRelative(href) || href.startsWith('/api/')) return href;
            const hashAt = href.indexOf('#');
            const path = hashAt === -1 ? href : href.slice(0, hashAt);
            const hash = hashAt === -1 ? '' : href.slice(hashAt);
            const resolved = resolveRel(path);
            if (image) {
                return `/api/workspaces/${ws}/files/${resolved.split('/').map(encodeURIComponent).join('/')}${hash}`;
            }
            return `/v/${ws}?path=${encodeURIComponent(resolved)}`;
        };
        MDE.mdUrlRewrite = rewrite;

        let baseline = content;
        let alive = true;
        let live = null;
        const editor = MDE.createEditor({
            textarea,
            backdrop,
            container: root.querySelector('.code-editor'),
            onChange: (change) => {
                if (live) live.update(change);
                if (alive && onChange && editor.getValue() !== baseline) onChange();
            },
        });
        editor.setDetached(true);
        editor.setValue(content);
        const commands = MDE.createCommands(editor);

        // 选区格式工具条：选中文字时浮在选区上方（空间不够放下方）
        const selbar = document.createElement('div');
        selbar.className = 'md-live-selbar';
        selbar.setAttribute('role', 'toolbar');
        selbar.setAttribute('aria-label', '文字格式');
        selbar.hidden = true;
        selbar.innerHTML = SEL_BUTTONS.map(([cmd, label, icon]) =>
            `<button type="button" tabindex="-1" data-command="${cmd}"`
            + `${INLINE_COMMANDS[cmd] ? ' aria-pressed="false"' : ''} aria-label="${label}" title="${label}">`
            + `<svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${icon}</svg></button>`
        ).join('');
        root.appendChild(selbar);
        let dismissed = null;

        const selKey = (s) => (s ? `${s.start}:${s.end}` : null);
        const hideSelbar = () => { selbar.hidden = true; };

        function placeSelbar(rect) {
            const width = selbar.offsetWidth;
            const height = selbar.offsetHeight;
            const viewW = document.documentElement.clientWidth;
            const viewH = window.innerHeight;
            const above = rect.top - height - 8;
            const below = rect.bottom + 8;
            const top = above >= 8 ? above
                : below + height <= viewH - 8 ? below
                : Math.max(8, viewH - height - 8);
            const left = rect.left + rect.width / 2 - width / 2;
            selbar.style.left = clamp(left, 8, Math.max(8, viewW - width - 8)) + 'px';
            selbar.style.top = clamp(top, 8, Math.max(8, viewH - height - 8)) + 'px';
        }

        function refreshSelbar() {
            if (!alive || !live) return;
            const state = live.selectionState();
            const key = selKey(state);
            if (dismissed && dismissed !== key) dismissed = null;
            if (!state || state.collapsed || PLAIN_KINDS.has(state.kind) || dismissed === key) return hideSelbar();
            const rect = live.selectionRect();
            if (!rect) return hideSelbar();
            selbar.querySelectorAll('[data-command][aria-pressed]').forEach((btn) => {
                const name = INLINE_COMMANDS[btn.dataset.command];
                btn.setAttribute('aria-pressed', String(name ? commands.isActive(name) : false));
            });
            selbar.hidden = false;
            placeSelbar(rect);
        }

        live = MDE.createLive({
            root: liveDoc,
            scroller,
            editor,
            toast: onToast,
            onSelection: refreshSelbar,
            onKey: (key) => {
                if (key === 'Escape' && !selbar.hidden) {
                    dismissed = selKey(live.selectionState());
                    hideSelbar();
                    return true;
                }
                return false;
            },
        });
        live.show({});

        // highlight.js / KaTeX 加载完成：重渲染等待它们的块（每个实例都要监听）
        MDE.loader.onLoad(() => {
            if (alive) live.refreshLibraries();
        });

        // 链接 Ctrl/⌘+单击打开、代码块复制（实时模式下普通单击链接是编辑）。
        // 挂在 liveDoc 上：比 live.js 的 scroller 监听先跑，preventDefault 后
        // live.js 不会把这次点击当成进入块编辑。
        liveDoc.addEventListener('click', (e) => {
            const copy = e.target.closest('.code-copy');
            if (copy) {
                e.preventDefault();
                copyCode(copy);
                return;
            }
            const a = e.target.closest('a[href]');
            if (!a || (!(e.ctrlKey || e.metaKey) && !a.closest('.toc'))) return;
            e.preventDefault();
            const href = a.getAttribute('href') || '';
            if (href.startsWith('#')) {
                let id = href.slice(1);
                try { id = decodeURIComponent(id); } catch (err) { /* 保持原样 */ }
                const target = liveDoc.querySelector('#' + CSS.escape(id));
                if (target) {
                    const top = target.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop - 16;
                    scroller.scrollTo({ top, behavior: 'smooth' });
                }
            } else if (MDE.markdown.safeUrl(href)) {
                window.open(href, '_blank', 'noopener');
            }
        });

        function copyCode(button) {
            const block = button.closest('.code-block');
            const input = block.querySelector('textarea');
            const code = input ? input.value : (block.querySelector('code') ? block.querySelector('code').textContent : '');
            const label = button.querySelector('span');
            const done = (ok) => {
                if (label) label.textContent = ok ? '已复制' : '复制失败';
                button.classList.toggle('is-copied', ok);
                setTimeout(() => {
                    if (label) label.textContent = '复制';
                    button.classList.remove('is-copied');
                }, 1600);
            };
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(code).then(() => done(true), () => done(false));
            } else {
                done(false);
            }
        }

        // 工具条按钮：不抢焦点（保住选区和编辑器焦点），命令走内核 commands
        selbar.addEventListener('mousedown', (e) => e.preventDefault());
        selbar.addEventListener('click', (e) => {
            const btn = e.target.closest('button[data-command]');
            if (!btn || !live) return;
            const name = btn.dataset.command;
            if (!live.beforeCommand(name)) {
                refreshSelbar();
                return;
            }
            if (name === 'clear-format') commands.clearInline();
            else commands.toggleInline(INLINE_COMMANDS[name]);
            refreshSelbar();
            requestAnimationFrame(refreshSelbar);
        });
        const onDocPointerDown = (e) => {
            if (!selbar.contains(e.target)) requestAnimationFrame(refreshSelbar);
        };
        const onWindowResize = () => refreshSelbar();
        document.addEventListener('pointerdown', onDocPointerDown, true);
        window.addEventListener('resize', onWindowResize);
        scroller.addEventListener('scroll', refreshSelbar);
        scroller.addEventListener('focusout', () => requestAnimationFrame(refreshSelbar));

        if (onScroll) {
            scroller.addEventListener('scroll', onScroll);
        }

        return {
            getValue: () => editor.getValue(),
            setValue(value) {
                const text = normalizeNewlines(value);
                baseline = text;
                editor.setValue(text);
                live.update();
            },
            setBaseline(value) { baseline = value; },
            getScrollTop: () => scroller.scrollTop,
            setScrollTop(value) { scroller.scrollTop = value || 0; },
            containsFocus: () => root.contains(document.activeElement),
            focus() {
                scroller.focus({ preventScroll: true });
            },
            destroy() {
                alive = false;
                try {
                    if (typeof live.destroy === 'function') live.destroy();
                    else live.hide();
                } catch (e) { /* ignore */ }
                document.removeEventListener('pointerdown', onDocPointerDown, true);
                window.removeEventListener('resize', onWindowResize);
                if (onScroll) scroller.removeEventListener('scroll', onScroll);
                if (MDE.mdUrlRewrite === rewrite) MDE.mdUrlRewrite = null;
                root.remove();
            },
        };
    }

    window.CiliMdLive = { create };
})();
