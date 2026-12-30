// ── file-tree.js ── 工作区文件树（VS Code 风格）+ 右侧只读预览面板
// 依赖 utils.js：getFileIcon / renderMarkdownWithLinks / showToast / escapeHtml（文件大小格式化在本文件内）
// 由 app.js 在切换工作区后调用 FileTree.setWorkspace(currentWorkspace | null)

const FileTree = (() => {
    'use strict';

    const KEYS = {
        tree: 'cili_ft_state',
        filesHeight: 'cili_ft_files_height',
        filesCollapsed: 'cili_ft_files_collapsed',
        previewWidth: 'cili_preview_width',
        previewOpen: 'cili_preview_open',
        previewLast: 'cili_preview_last',
    };

    const INDENT = 14;
    const ROW_BASE = 8;
    const MAX_ROWS = 3000;
    const MAX_DIRS = 200;
    const MAX_EXPANDED = 100;
    const AUTO_REFRESH_MS = 400;
    const PREVIEW_DEFAULT_WIDTH = 420;
    const PREVIEW_MIN_WIDTH = 280;
    // 拖拽预览宽度时给对话区保留的最小宽度
    const PREVIEW_MIN_CHAT_WIDTH = 320;

    const MD_EXTS = new Set(['md', 'markdown', 'mmd']);
    const HTML_EXTS = new Set(['html', 'htm']);
    const IMAGE_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'ico', 'svg']);
    const AUDIO_EXTS = new Set(['mp3', 'wav', 'ogg', 'm4a', 'flac', 'aac']);
    const VIDEO_EXTS = new Set(['mp4', 'webm', 'ogv']);
    const OFFICE_EXTS = new Set([
        'doc', 'docx', 'docm', 'rtf', 'xls', 'xlsx', 'xlsm', 'xlsb',
        'ppt', 'pptx', 'pptm', 'ppsx', 'ppsm', 'potx',
    ]);
    const TEXT_EXTS = new Set([
        'txt', 'md', 'markdown', 'js', 'mjs', 'cjs', 'ts', 'tsx', 'jsx', 'css', 'scss',
        'less', 'xml', 'json', 'jsonl', 'yaml', 'yml', 'toml', 'ini',
        'cfg', 'conf', 'log', 'py', 'pyw', 'java', 'kt', 'kts', 'c', 'cpp', 'h', 'hpp',
        'cs', 'go', 'rs', 'rb', 'php', 'swift', 'm', 'sh', 'bash', 'zsh', 'bat', 'cmd',
        'ps1', 'sql', 'vue', 'svelte', 'astro', 'tex', 'latex', 'csv', 'tsv',
        'env', 'gitignore', 'dockerfile', 'makefile', 'gradle', 'properties',
    ]);

    const state = {
        ws: null,
        token: 0,
        dirs: new Map(),          // dir -> { items, loading, error, loadedAt }
        inflight: new Map(),      // dir -> Promise
        expanded: new Set(),
        selected: null,
        focusPath: null,
        rows: [],
        restoreScroll: null,
        search: {
            query: '',
            items: null,
            loading: false,
            error: null,
            truncated: false,
            timer: null,
            seq: 0,
        },
        preview: {
            open: false,
            path: null,
            mtime: null,
            mtimeNs: null,
            size: null,
            encoding: null,
            truncated: false,
            content: null,
            wrap: false,
            requestToken: 0,
            scrollTop: 0,
            editor: null,            // CodeMirror EditorView（只读/可编辑共用）
            wrapCompartment: null,   // 切换换行的 Compartment
            themeCompartment: null,  // 切换明暗主题的 Compartment
            editing: false,
            dirty: false,
            baselineMtimeNs: null,   // 进入编辑时从预览拿到的 mtime_ns（字符串）
            baselineSize: null,      // 进入编辑时的 size
            live: null,              // Markdown 实时编辑器控制器（md-live-editor.js）
            lastContext: null,       // 关闭预览时保留的最后上下文（关闭预览不自动移除附件）
            lastContextWs: null,     // lastContext 所属工作区 uuid
            contextWs: null,         // 当前预览内容所属工作区 uuid
        },
    };

    let el = null;
    let initialized = false;
    let booted = false;
    let saveTimer = null;
    let refreshTimer = null;
    let previewScrollTimer = null;
    let treeScrollTimer = null;
    let ctxMenu = null;

    // ---------- 通用 ----------
    function normalizePath(value) {
        return String(value || '').replace(/\\/g, '/').replace(/^\/+|\/+$/g, '');
    }

    function basename(path) {
        const s = normalizePath(path);
        const i = s.lastIndexOf('/');
        return i === -1 ? s : s.slice(i + 1);
    }

    function extOf(name) {
        const i = name.lastIndexOf('.');
        return i <= 0 ? '' : name.slice(i + 1).toLowerCase();
    }

    function categoryOf(path) {
        const name = basename(path);
        const ext = extOf(name);
        if (MD_EXTS.has(ext)) return 'markdown';
        if (HTML_EXTS.has(ext)) return 'html';
        if (IMAGE_EXTS.has(ext)) return 'image';
        if (ext === 'pdf') return 'pdf';
        if (AUDIO_EXTS.has(ext)) return 'audio';
        if (VIDEO_EXTS.has(ext)) return 'video';
        if (OFFICE_EXTS.has(ext)) return 'office';
        if (TEXT_EXTS.has(ext)) return 'text';
        return 'probe';
    }

    function formatSize(bytes) {
        if (bytes === null || bytes === undefined) return '';
        if (bytes < 1024) return `${bytes} B`;
        if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
        if (bytes < 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(2)} MB`;
        return `${(bytes / 1024 / 1024 / 1024).toFixed(2)} GB`;
    }

    function clamp(value, min, max) {
        return Math.min(max, Math.max(min, value));
    }

    function readJSON(key, fallback) {
        try {
            const value = JSON.parse(localStorage.getItem(key) || 'null');
            return value === null ? fallback : value;
        } catch (e) {
            return fallback;
        }
    }

    function writeJSON(key, value) {
        try {
            localStorage.setItem(key, JSON.stringify(value));
        } catch (e) { /* localStorage 不可用则忽略 */ }
    }

    function readNum(key, fallback) {
        const value = parseInt(localStorage.getItem(key), 10);
        return Number.isFinite(value) ? value : fallback;
    }

    function toast(message) {
        if (typeof showToast === 'function') showToast(message);
    }

    function wsQuery() {
        return `workspace_uuid=${encodeURIComponent(state.ws?.uuid || '')}`;
    }

    function encodePath(path) {
        return normalizePath(path).split('/').map(encodeURIComponent).join('/');
    }

    function fileUrl(path, extra) {
        return `/api/files/${encodePath(path)}?${wsQuery()}${extra || ''}`;
    }

    function workspaceFileUrl(path, version) {
        const base = `/api/workspaces/${encodeURIComponent(state.ws?.uuid || '')}/files/${encodePath(path)}`;
        return version ? `${base}?v=${encodeURIComponent(version)}` : base;
    }

    function previewUrl(path, ifMtimeNs) {
        const base = `/api/file-preview?${wsQuery()}&path=${encodeURIComponent(normalizePath(path))}`;
        return ifMtimeNs ? `${base}&if_mtime_ns=${encodeURIComponent(ifMtimeNs)}` : base;
    }

    // ---------- 持久化 ----------
    function treeStore() {
        const all = readJSON(KEYS.tree, {});
        return all && typeof all === 'object' ? all : {};
    }

    function saveTreeState() {
        if (!state.ws) return;
        const all = treeStore();
        all[state.ws.uuid] = {
            expanded: Array.from(state.expanded).slice(-MAX_EXPANDED),
            selected: state.selected || null,
            scrollTop: el ? el.tree.scrollTop : 0,
        };
        writeJSON(KEYS.tree, all);
    }

    function scheduleSaveTreeState() {
        clearTimeout(saveTimer);
        saveTimer = setTimeout(saveTreeState, 300);
    }

    function savePreviewState() {
        try {
            localStorage.setItem(KEYS.previewOpen, state.preview.open ? '1' : '0');
        } catch (e) { /* ignore */ }
        if (!state.ws || !state.preview.path) return;
        const all = readJSON(KEYS.previewLast, {});
        const store = all && typeof all === 'object' ? all : {};
        store[state.ws.uuid] = {
            path: state.preview.path,
            scrollTop: state.preview.scrollTop,
            wrap: state.preview.wrap,
            mtime: state.preview.mtime,
        };
        writeJSON(KEYS.previewLast, store);
    }

    function loadTreeState() {
        const entry = treeStore()[state.ws.uuid] || {};
        state.expanded = new Set((entry.expanded || []).map(normalizePath).filter(Boolean));
        state.selected = entry.selected ? normalizePath(entry.selected) : null;
        state.focusPath = state.selected;
        state.restoreScroll = Number.isFinite(entry.scrollTop) ? entry.scrollTop : null;
    }

    // ---------- 数据层 ----------
    function normalizeItem(item) {
        return {
            name: item.name,
            path: normalizePath(item.path),
            is_file: !!item.is_file,
            size: item.size,
            modified: item.modified,
        };
    }

    function pruneDirs() {
        if (state.dirs.size <= MAX_DIRS) return;
        const removable = Array.from(state.dirs.keys())
            .filter((dir) => dir !== '' && !state.expanded.has(dir))
            .sort((a, b) => (state.dirs.get(a)?.loadedAt || 0) - (state.dirs.get(b)?.loadedAt || 0));
        while (state.dirs.size > MAX_DIRS && removable.length) {
            state.dirs.delete(removable.shift());
        }
    }

    // 展开目录恢复会对多个目录并行 loadDir，逐次同步 render 会重建整棵树多次；
    // 统一用 rAF 合并到下一帧渲染一次。
    let renderFrame = null;
    function scheduleRender() {
        if (renderFrame !== null) return;
        renderFrame = requestAnimationFrame(() => {
            renderFrame = null;
            render();
        });
    }

    async function loadDir(dir, opts = {}) {
        if (!state.ws) return null;
        const token = state.token;
        const current = state.dirs.get(dir) || {};
        if (!opts.force && current.items) return current.items;
        if (state.inflight.has(dir)) return state.inflight.get(dir);

        state.dirs.set(dir, { ...current, loading: true, error: null });
        scheduleRender();

        const promise = (async () => {
            const res = await fetch(`/api/files?${wsQuery()}&path=${encodeURIComponent(dir)}`);
            if (res.status === 404 && dir !== '') {
                // 持久化的展开状态可能指向已删除/重命名的目录：静默清理，
                // 不渲染错误节点，也不反复重试。
                // 根目录 404 说明工作区本身有问题，仍按错误展示。
                if (token === state.token) {
                    state.expanded.delete(dir);
                    for (const p of Array.from(state.expanded)) {
                        if (p.startsWith(dir + '/')) state.expanded.delete(p);
                    }
                    state.dirs.delete(dir);
                    scheduleSaveTreeState();
                }
                return null;
            }
            if (!res.ok) {
                let detail = `HTTP ${res.status}`;
                try {
                    const data = await res.json();
                    if (data && data.detail) detail = data.detail;
                } catch (e) { /* ignore */ }
                throw new Error(detail);
            }
            const data = await res.json();
            if (token !== state.token) return null;
            const items = (data.items || []).map(normalizeItem);
            state.dirs.set(dir, { items, loadedAt: Date.now(), loading: false, error: null });
            pruneDirs();
            return items;
        })();

        state.inflight.set(dir, promise);
        try {
            return await promise;
        } catch (err) {
            if (token === state.token) {
                state.dirs.set(dir, {
                    ...(state.dirs.get(dir) || {}),
                    items: current.items || null,
                    loading: false,
                    error: err.message || '加载失败',
                });
            }
            return null;
        } finally {
            state.inflight.delete(dir);
            if (token === state.token) scheduleRender();
        }
    }

    function findItem(path) {
        for (const entry of state.dirs.values()) {
            if (!entry.items) continue;
            for (const item of entry.items) {
                if (item.path === path) return item;
            }
        }
        return null;
    }

    function expandPath(path) {
        state.expanded.delete(path);
        state.expanded.add(path);
        while (state.expanded.size > MAX_EXPANDED) {
            state.expanded.delete(state.expanded.values().next().value);
        }
    }

    function toggleDir(path, forceOpen) {
        const isOpen = state.expanded.has(path);
        const next = forceOpen === undefined ? !isOpen : forceOpen;
        if (next === isOpen) return;
        if (next) {
            expandPath(path);
            if (!state.dirs.get(path)?.items) loadDir(path);
        } else {
            state.expanded.delete(path);
        }
        scheduleSaveTreeState();
        render();
    }

    function collapseTree(path) {
        if (path === undefined) {
            state.expanded.clear();
        } else {
            for (const dir of Array.from(state.expanded)) {
                if (dir.startsWith(path + '/')) state.expanded.delete(dir);
            }
        }
        scheduleSaveTreeState();
        render();
    }

    function restoreExpansion() {
        const dirs = Array.from(state.expanded).sort(
            (a, b) => a.split('/').length - b.split('/').length
        );
        let pruned = false;
        for (const dir of dirs) {
            if (!state.expanded.has(dir)) continue;  // 已被上层清理
            // 父目录已加载时先核对：已删除/重命名的目录直接从展开状态剔除，
            // 不发请求。
            const slash = dir.lastIndexOf('/');
            const parent = slash >= 0 ? dir.slice(0, slash) : '';
            const parentEntry = state.dirs.get(parent);
            if (parentEntry?.items
                    && !parentEntry.items.some((it) => !it.is_file && it.path === dir)) {
                state.expanded.delete(dir);
                pruned = true;
                continue;
            }
            loadDir(dir);
        }
        if (pruned) scheduleSaveTreeState();
    }

    // ---------- 渲染层 ----------
    function buildRows() {
        if (state.search.query) {
            return (state.search.items || []).map((item) => ({
                item: { ...item, displayName: item.path },
                level: 0,
                type: 'file',
            }));
        }

        const rows = [];

        const walk = (dir, level) => {
            if (rows.length >= MAX_ROWS) return;
            const entry = state.dirs.get(dir);
            if (!entry || !entry.items) return;
            for (const item of entry.items) {
                if (rows.length >= MAX_ROWS) return;
                rows.push({ item, level, type: item.is_file ? 'file' : 'dir' });
                if (!item.is_file && state.expanded.has(item.path)) {
                    const child = state.dirs.get(item.path);
                    if (child?.loading && !child.items) {
                        rows.push({ level: level + 1, dir: item.path, type: 'loading' });
                    } else if (child?.error && !child.items) {
                        rows.push({
                            level: level + 1,
                            dir: item.path,
                            type: 'error',
                            error: child.error,
                        });
                    } else {
                        walk(item.path, level + 1);
                    }
                }
            }
        };

        walk('', 0);

        if (rows.length === 0) {
            const root = state.dirs.get('');
            if (root?.loading) rows.push({ level: 0, dir: '', type: 'loading' });
            else if (root?.error) rows.push({ level: 0, dir: '', type: 'error', error: root.error });
        }
        return rows;
    }

    function emptyNode(text, cls) {
        const div = document.createElement('div');
        div.className = cls || 'file-tree-empty';
        div.textContent = text;
        return div;
    }

    function guideNode(index) {
        const span = document.createElement('span');
        span.className = 'ft-guide';
        span.style.left = `${ROW_BASE + index * INDENT + 7}px`;
        return span;
    }

    function renderRow(row, index) {
        const div = document.createElement('div');
        div.className = 'ft-row';
        div.id = `ft-row-${index}`;
        div.dataset.index = String(index);
        div.setAttribute('role', 'treeitem');
        div.setAttribute('aria-level', String(row.level + 1));
        div.style.paddingLeft = `${ROW_BASE + row.level * INDENT}px`;

        if (row.type === 'loading' || row.type === 'error') {
            div.classList.add('muted');
            for (let i = 0; i < row.level; i++) div.appendChild(guideNode(i));
            const name = document.createElement('span');
            name.className = 'ft-name';
            name.textContent = row.type === 'loading'
                ? '加载中…'
                : `加载失败：${row.error || '未知错误'}`;
            div.appendChild(name);
            if (row.type === 'error') {
                const retry = document.createElement('button');
                retry.type = 'button';
                retry.className = 'ft-retry';
                retry.textContent = '重试';
                retry.addEventListener('click', (event) => {
                    event.stopPropagation();
                    loadDir(row.dir, { force: true });
                });
                div.appendChild(retry);
            }
            return div;
        }

        const item = row.item;
        div.dataset.path = item.path;
        div.dataset.type = row.type;
        if (item.path === state.selected) div.classList.add('selected');
        if (item.path === state.focusPath) div.classList.add('focused');
        div.setAttribute('aria-selected', item.path === state.selected ? 'true' : 'false');
        if (row.type === 'dir') {
            const open = state.expanded.has(item.path);
            div.setAttribute('aria-expanded', open ? 'true' : 'false');
            if (open) div.classList.add('expanded');
        }

        for (let i = 0; i < row.level; i++) div.appendChild(guideNode(i));

        const chevron = document.createElement('span');
        chevron.className = 'ft-chevron' + (row.type === 'dir' ? '' : ' spacer');
        chevron.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" '
            + 'stroke="currentColor" stroke-width="2"><polyline points="9 18 15 12 9 6"/></svg>';
        div.appendChild(chevron);

        const icon = document.createElement('span');
        icon.className = 'ft-icon';
        if (row.type === 'dir') {
            icon.textContent = state.expanded.has(item.path) ? '📂' : '📁';
        } else {
            icon.textContent = typeof getFileIcon === 'function' ? getFileIcon(item.name) : '📄';
        }
        div.appendChild(icon);

        const name = document.createElement('span');
        name.className = 'ft-name';
        name.textContent = item.displayName || item.name;
        name.title = item.path;
        div.appendChild(name);

        return div;
    }

    function render() {
        if (!initialized || !el) return;
        const scrollTop = el.tree.scrollTop;
        state.rows = buildRows();
        el.tree.textContent = '';

        if (!state.ws) {
            el.tree.appendChild(emptyNode('选择一个工作区'));
        } else if (state.rows.length === 0) {
            if (state.search.query) {
                if (state.search.loading) el.tree.appendChild(emptyNode('搜索中…'));
                else if (state.search.error) el.tree.appendChild(emptyNode(`搜索失败：${state.search.error}`));
                else el.tree.appendChild(emptyNode('没有匹配的文件'));
            } else {
                const root = state.dirs.get('');
                if (root?.loading) el.tree.appendChild(emptyNode('加载中…'));
                else if (root?.error) el.tree.appendChild(emptyNode(`加载失败：${root.error}`));
                else if (root?.items) el.tree.appendChild(emptyNode('空目录'));
                else el.tree.appendChild(emptyNode(state.ws ? '加载中…' : '选择一个工作区'));
            }
        } else {
            const frag = document.createDocumentFragment();
            state.rows.forEach((row, index) => frag.appendChild(renderRow(row, index)));
            el.tree.appendChild(frag);
        }

        updateStatus();
        updateAria();
        el.tree.scrollTop = state.restoreScroll !== null ? state.restoreScroll : scrollTop;
        state.restoreScroll = null;
    }

    function updateStatus() {
        if (!el) return;
        let text = '';
        if (state.search.query) {
            if (state.search.truncated) {
                text = `匹配项过多，仅显示前 ${state.search.items ? state.search.items.length : 0} 个`;
            } else if (state.search.error) {
                text = `搜索失败：${state.search.error}`;
            }
        } else if (state.ws && state.rows.length >= MAX_ROWS) {
            text = `仅显示前 ${MAX_ROWS} 项，请折叠部分目录后查看`;
        } else {
            const root = state.dirs.get('');
            if (root?.error && root?.items) text = `刷新失败：${root.error}`;
        }
        el.treeStatus.textContent = text;
        el.treeStatus.hidden = !text;
    }

    function updateAria() {
        if (!el) return;
        const index = state.rows.findIndex((row) => row.item && row.item.path === state.focusPath);
        if (index >= 0) el.tree.setAttribute('aria-activedescendant', `ft-row-${index}`);
        else el.tree.removeAttribute('aria-activedescendant');
    }

    function focusRow(path) {
        state.focusPath = path || null;
        render();
        const index = state.rows.findIndex((row) => row.item && row.item.path === path);
        if (index >= 0) {
            const node = document.getElementById(`ft-row-${index}`);
            if (node) node.scrollIntoView({ block: 'nearest' });
        }
    }

    function selectFile(path) {
        state.selected = path;
        state.focusPath = path;
        scheduleSaveTreeState();
    }

    // ---------- 树交互 ----------
    function rowFromEvent(target) {
        const rowEl = target.closest ? target.closest('.ft-row') : null;
        if (!rowEl || !el.tree.contains(rowEl)) return null;
        const index = parseInt(rowEl.dataset.index, 10);
        return Number.isFinite(index) ? state.rows[index] : null;
    }

    function onTreeClick(event) {
        const row = rowFromEvent(event.target);
        if (!row || !row.item) return;
        if (row.type === 'dir') {
            toggleDir(row.item.path);
            focusRow(row.item.path);
        } else {
            selectFile(row.item.path);
            openPreview(row.item.path);
        }
    }

    function onTreeContextMenu(event) {
        const row = rowFromEvent(event.target);
        if (!row || !row.item) return;
        event.preventDefault();
        showContextMenu(event.clientX, event.clientY, row.item);
    }

    function onTreeKeyDown(event) {
        if (!state.rows.length) return;
        const index = state.rows.findIndex((row) => row.item && row.item.path === state.focusPath);
        const row = index >= 0 ? state.rows[index] : null;

        switch (event.key) {
            case 'ArrowDown':
                event.preventDefault();
                moveFocus(1);
                break;
            case 'ArrowUp':
                event.preventDefault();
                moveFocus(-1);
                break;
            case 'Home':
                event.preventDefault();
                focusFirst();
                break;
            case 'End':
                event.preventDefault();
                focusLast();
                break;
            case 'ArrowRight':
                if (!row || !row.item) return;
                event.preventDefault();
                if (row.type === 'dir') {
                    if (!state.expanded.has(row.item.path)) toggleDir(row.item.path, true);
                    else focusFirstChild(index, row);
                }
                break;
            case 'ArrowLeft':
                if (!row || !row.item) return;
                event.preventDefault();
                if (row.type === 'dir' && state.expanded.has(row.item.path)) {
                    toggleDir(row.item.path, false);
                } else {
                    focusParent(row);
                }
                break;
            case 'Enter':
                if (!row || !row.item) return;
                event.preventDefault();
                if (row.type === 'dir') toggleDir(row.item.path);
                else {
                    selectFile(row.item.path);
                    openPreview(row.item.path);
                }
                break;
            case ' ':
                if (!row || row.type !== 'dir') return;
                event.preventDefault();
                toggleDir(row.item.path);
                break;
            case 'Escape':
                state.focusPath = null;
                render();
                break;
            default:
                break;
        }
    }

    function moveFocus(delta) {
        const indexes = state.rows.map((row, i) => (row.item ? i : -1)).filter((i) => i >= 0);
        if (!indexes.length) return;
        const current = state.rows.findIndex((row) => row.item && row.item.path === state.focusPath);
        let pos = indexes.indexOf(current);
        if (pos === -1) pos = delta > 0 ? -1 : indexes.length;
        pos = clamp(pos + delta, 0, indexes.length - 1);
        focusRow(state.rows[indexes[pos]].item.path);
    }

    function focusFirst() {
        const index = state.rows.findIndex((row) => row.item);
        if (index >= 0) focusRow(state.rows[index].item.path);
    }

    function focusLast() {
        for (let i = state.rows.length - 1; i >= 0; i--) {
            if (state.rows[i].item) {
                focusRow(state.rows[i].item.path);
                return;
            }
        }
    }

    function focusFirstChild(index, row) {
        for (let i = index + 1; i < state.rows.length; i++) {
            const next = state.rows[i];
            if (next.level <= row.level) break;
            if (next.item && next.level === row.level + 1) {
                focusRow(next.item.path);
                return;
            }
        }
    }

    function focusParent(row) {
        const path = row.item?.path || '';
        const cut = path.lastIndexOf('/');
        if (cut === -1) return;
        focusRow(path.slice(0, cut));
    }

    // ---------- 右键菜单 ----------
    function closeContextMenu() {
        if (ctxMenu) {
            ctxMenu.remove();
            ctxMenu = null;
        }
    }

    function copyText(text, okMessage = '已复制路径') {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(
                () => toast(okMessage),
                () => toast('复制失败')
            );
            return;
        }
        const area = document.createElement('textarea');
        area.value = text;
        document.body.appendChild(area);
        area.select();
        try {
            document.execCommand('copy');
            toast(okMessage);
        } catch (e) {
            toast('复制失败');
        }
        area.remove();
    }

    function copyPath(path) {
        copyText(normalizePath(path));
    }

    function localPath(path) {
        const clean = normalizePath(path);
        const root = String(state.ws?.directory || '').replace(/[\\/]+$/, '');
        if (!root) return clean;
        const sep = root.includes('\\') ? '\\' : '/';
        return root + sep + clean.split('/').join(sep);
    }

    function copyPreviewLocalPath() {
        if (!state.preview.path) return;
        copyText(localPath(state.preview.path), '已复制本地路径');
    }

    async function openNativeFile(path) {
        if (!state.ws) return;
        try {
            const res = await fetch('/api/open-file', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    workspace_uuid: state.ws.uuid,
                    path: normalizePath(path),
                }),
            });
            if (!res.ok) {
                let detail = `HTTP ${res.status}`;
                try {
                    const data = await res.json();
                    if (data && data.detail) detail = data.detail;
                } catch (e) { /* ignore */ }
                throw new Error(detail);
            }
            toast(`已用默认程序打开 ${basename(path)}`);
        } catch (err) {
            toast('打开文件失败：' + (err.message || '未知错误'));
        }
    }

    async function openInExplorer(path) {
        if (!state.ws) return;
        try {
            const res = await fetch('/api/open-in-explorer', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    workspace_uuid: state.ws.uuid,
                    path: normalizePath(path),
                }),
            });
            if (!res.ok) {
                let detail = `HTTP ${res.status}`;
                try {
                    const data = await res.json();
                    if (data && data.detail) detail = data.detail;
                } catch (e) { /* ignore */ }
                throw new Error(detail);
            }
            toast('已在资源管理器中打开');
        } catch (err) {
            toast('打开资源管理器失败：' + (err.message || '未知错误'));
        }
    }

    function parentOf(path) {
        const clean = normalizePath(path);
        const cut = clean.lastIndexOf('/');
        return cut === -1 ? '' : clean.slice(0, cut);
    }

    async function ensureExpanded(dir) {
        if (!dir || !state.ws) return;
        if (!state.expanded.has(dir)) {
            state.expanded.add(dir);
            scheduleSaveTreeState();
        }
        if (!state.dirs.get(dir)?.items) await loadDir(dir);
    }

    function remapPaths(oldPath, newPath) {
        const map = (p) => {
            if (p === oldPath) return newPath;
            if (p.startsWith(oldPath + '/')) return newPath + p.slice(oldPath.length);
            return p;
        };
        state.expanded = new Set(Array.from(state.expanded, map));
        if (state.selected) state.selected = map(state.selected);
        if (state.focusPath) state.focusPath = map(state.focusPath);
        for (const key of Array.from(state.dirs.keys())) {
            if (key === oldPath || key.startsWith(oldPath + '/')) state.dirs.delete(key);
        }
        if (state.preview.path) {
            const mapped = map(state.preview.path);
            if (mapped !== state.preview.path) {
                state.preview.path = mapped;
                state.preview.requestToken += 1;
                renderPreviewHeader(findItem(mapped));
                reloadPreview({ preserveScroll: true });
            }
        }
        if (state.preview.lastContext && state.preview.lastContext.path) {
            const mapped = map(state.preview.lastContext.path);
            if (mapped !== state.preview.lastContext.path) {
                state.preview.lastContext = { ...state.preview.lastContext, path: mapped };
            }
        }
        restoreExpansion();
        scheduleSaveTreeState();
    }

    function forgetPaths(path) {
        const inside = (p) => p === path || p.startsWith(path + '/');
        state.expanded = new Set(Array.from(state.expanded).filter((p) => !inside(p)));
        if (state.selected && inside(state.selected)) state.selected = null;
        if (state.focusPath && inside(state.focusPath)) state.focusPath = null;
        for (const key of Array.from(state.dirs.keys())) {
            if (inside(key)) state.dirs.delete(key);
        }
        if (state.preview.path && inside(state.preview.path)) {
            state.preview.path = null;
            closePreview();
        }
        if (state.preview.lastContext && inside(state.preview.lastContext.path)) {
            state.preview.lastContext = null;
            state.preview.lastContextWs = null;
            notifyEditorContextChanged();
        }
        scheduleSaveTreeState();
    }

    function validEntryName(name) {
        if (!name) return false;
        const backslash = String.fromCharCode(92);
        return !name.includes('/') && !name.includes(backslash);
    }

    async function createFileIn(dir) {
        const raw = prompt('请输入文件名：');
        const name = (raw || '').trim();
        if (!name) return;
        if (!validEntryName(name)) {
            toast('名称不能包含路径分隔符');
            return;
        }
        try {
            await createFile(dir, name, 'file', '');
            await ensureExpanded(dir);
            await refreshTree();
            toast('已创建文件');
        } catch (err) {
            toast('创建失败：' + (err.message || '未知错误'));
        }
    }

    async function createFolderIn(dir) {
        const raw = prompt('请输入文件夹名：');
        const name = (raw || '').trim();
        if (!name) return;
        if (!validEntryName(name)) {
            toast('名称不能包含路径分隔符');
            return;
        }
        try {
            await createFile(dir, name, 'folder');
            await ensureExpanded(dir);
            await refreshTree();
            toast('已创建文件夹');
        } catch (err) {
            toast('创建失败：' + (err.message || '未知错误'));
        }
    }

    async function renameEntry(path) {
        if (!state.ws) return;
        if (state.preview.editing && state.preview.dirty && previewTouches(path)) {
            toast('有未保存的修改，请先保存或退出编辑');
            return;
        }
        const oldName = basename(path);
        const raw = prompt('请输入新名称：', oldName);
        const newName = (raw || '').trim();
        if (!newName || newName === oldName) return;
        if (!validEntryName(newName)) {
            toast('名称不能包含路径分隔符');
            return;
        }
        const parent = parentOf(path);
        const newPath = parent ? `${parent}/${newName}` : newName;
        try {
            await renameFile(path, newPath);
            remapPaths(path, newPath);
            await refreshTree();
            toast('已重命名');
        } catch (err) {
            toast('重命名失败：' + (err.message || '未知错误'));
        }
    }

    async function deleteEntry(path, isDir) {
        if (!state.ws) return;
        if (state.preview.editing && state.preview.dirty && previewTouches(path)) {
            toast('有未保存的修改，请先保存或退出编辑');
            return;
        }
        const name = basename(path);
        const message = isDir
            ? `确定删除文件夹「${name}」及其全部内容吗？`
            : `确定删除「${name}」吗？`;
        if (!confirm(message)) return;
        try {
            const result = await deleteFiles([path]);
            const errors = result && result.errors ? result.errors : [];
            if (errors.length) {
                toast('删除失败：' + (errors[0].error || '未知错误'));
                return;
            }
            forgetPaths(path);
            await refreshTree();
            toast('已删除');
        } catch (err) {
            toast('删除失败：' + (err.message || '未知错误'));
        }
    }

    function pickFilesForUpload(dir) {
        if (!state.ws) return;
        const input = document.createElement('input');
        input.type = 'file';
        input.multiple = true;
        input.style.display = 'none';
        document.body.appendChild(input);
        const cleanup = () => input.remove();
        input.addEventListener('cancel', cleanup);
        input.addEventListener('change', async () => {
            const files = Array.from(input.files || []);
            cleanup();
            if (!files.length) return;
            try {
                const result = await uploadFiles(dir, files);
                const errors = result && result.errors ? result.errors : [];
                if (errors.length) {
                    toast('部分文件上传失败：' + (errors[0].error || '未知错误'));
                } else {
                    toast(`已上传 ${files.length} 个文件`);
                }
                await ensureExpanded(dir);
                await refreshTree();
            } catch (err) {
                toast('上传失败：' + (err.message || '未知错误'));
            }
        });
        input.click();
    }

    // 文件树右键「添加到对话」：把当前文件加入输入区附件 chip（与「+ → 添加文件」同一套流程）
    function addFileToConversation(path) {
        const rel = normalizePath(path);
        if (!rel) return;
        if (typeof attachFilePath === 'function') {
            attachFilePath(rel);
        } else if (typeof pendingAttachments !== 'undefined') {
            if (!pendingAttachments.some((a) => a.path === rel)) {
                pendingAttachments.push({ path: rel, name: basename(rel), media_type: '' });
            }
            if (typeof renderComposerAttachments === 'function') renderComposerAttachments();
            if (typeof updateComposerButtons === 'function') updateComposerButtons();
        }
    }

    function showContextMenu(x, y, item) {
        closeContextMenu();
        const menu = document.createElement('div');
        menu.className = 'ft-context-menu';

        const entries = item.is_file
            ? [
                ['在文件资源管理器中显示', () => openInExplorer(item.path)],
                ['复制相对路径', () => copyPath(item.path)],
                ['-', null],
                ['添加到对话', () => addFileToConversation(item.path)],
                ['下载', () => window.open(fileUrl(item.path), '_blank', 'noopener')],
                ['-', null],
                ['重命名', () => renameEntry(item.path)],
                ['删除', () => deleteEntry(item.path, false)],
            ]
            : [
                [state.expanded.has(item.path) ? '折叠' : '展开', () => toggleDir(item.path)],
                ['全部折叠', () => collapseTree(item.path)],
                ['-', null],
                ['新建文件', () => createFileIn(item.path)],
                ['新建文件夹', () => createFolderIn(item.path)],
                ['上传', () => pickFilesForUpload(item.path)],
                ['-', null],
                ['在文件资源管理器中显示', () => openInExplorer(item.path)],
                ['复制相对路径', () => copyPath(item.path)],
                ['-', null],
                ['重命名', () => renameEntry(item.path)],
                ['删除', () => deleteEntry(item.path, true)],
            ];

        for (const [label, action] of entries) {
            if (label === '-') {
                const sep = document.createElement('div');
                sep.className = 'ft-context-sep';
                menu.appendChild(sep);
                continue;
            }
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'ft-context-item';
            if (label === '删除') btn.classList.add('danger');
            btn.textContent = label;
            btn.addEventListener('click', () => {
                closeContextMenu();
                action();
            });
            menu.appendChild(btn);
        }

        document.body.appendChild(menu);
        const rect = menu.getBoundingClientRect();
        menu.style.left = `${Math.min(x, window.innerWidth - rect.width - 8)}px`;
        menu.style.top = `${Math.min(y, window.innerHeight - rect.height - 8)}px`;
        ctxMenu = menu;
    }

    // ---------- 预览面板 ----------
    function isMaximized() {
        return !!el && el.pane.classList.contains('maximized');
    }

    function setMaximized(value) {
        if (!el) return;
        const on = !!value;
        el.pane.classList.toggle('maximized', on);
        const container = document.querySelector('.container');
        if (container) container.classList.toggle('preview-maximized', on);
        if (el.maximizeBtn) {
            el.maximizeBtn.title = on ? '还原预览' : '最大化预览';
            el.maximizeBtn.classList.toggle('active', on);
            el.maximizeBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
        }
        el.previewHandle.hidden = on || !state.preview.open;
        if (!on) applyPreviewWidth();
    }

    function openPane() {
        // 中间栏工作流面板与文件预览互斥：点文件时收起工作流面板。
        // 注意：工作流面板打开时只是把预览 hidden，state.preview.open 仍为 true，
        // 所以必须先处理工作流面板，不能在这里提前 return。
        const workflowPane = document.getElementById('workflow-pane');
        if (workflowPane && !workflowPane.hidden
                && window.WorkflowPane && typeof window.WorkflowPane.close === 'function') {
            try { window.WorkflowPane.close(false); } catch (e) { /* ignore */ }
        }
        if (state.preview.open) {
            el.pane.hidden = false;
            el.previewHandle.hidden = false;
            applyPreviewWidth();
            return;
        }
        state.preview.open = true;
        el.pane.hidden = false;
        el.previewHandle.hidden = false;
        applyPreviewWidth();
        savePreviewState();
    }

    function closePreview() {
        if (!state.preview.open) return;
        if (state.preview.editing && state.preview.dirty && !confirmDiscard()) return;
        // 关闭预览不自动移除附件：保留最后一次选区上下文供输入区 chip 继续引用
        // （仅打开预览、没有选区时不产生附件）
        const wsUuid = state.ws?.uuid || null;
        if (state.preview.contextWs === wsUuid) {
            const closedCtx = getEditorContext();
            if (closedCtx && closedCtx.selection) {
                state.preview.lastContext = closedCtx;
                state.preview.lastContextWs = wsUuid;
            }
        }
        exitEditingState();
        state.preview.open = false;
        state.preview.requestToken += 1;
        setMaximized(false);
        el.pane.hidden = true;
        el.previewHandle.hidden = true;
        clearPreviewBody();
        savePreviewState();
        notifyEditorContextChanged();
    }

    function openPreview(path, opts = {}) {
        if (!state.ws) return;
        const clean = normalizePath(path);
        if (!clean) return;
        const item = findItem(clean);
        if (item && !item.is_file) return;
        if (categoryOf(clean) === 'office') {
            // Office 文件不走网页预览：直接交给本机默认程序（Word/WPS 等）
            if (!opts.restore) openNativeFile(clean);
            return;
        }

        const changed = state.preview.path !== clean;
        if (state.preview.editing && state.preview.dirty && !confirmDiscard()) return;
        exitEditingState();

        selectFile(clean);
        openPane();

        if (changed) {
            state.preview.content = null;
            state.preview.mtimeNs = null;
            state.preview.size = null;
            state.preview.encoding = null;
            state.preview.truncated = false;
        }
        state.preview.path = clean;
        state.preview.contextWs = state.ws?.uuid || null;
        state.preview.mtime = item?.modified ?? null;
        state.preview.requestToken += 1;
        if (changed && !opts.restore) state.preview.scrollTop = 0;
        savePreviewState();

        render();
        renderPreviewHeader(item);
        renderPreviewBody();
        notifyEditorContextChanged();
    }

    function renderPreviewHeader(item) {
        const name = basename(state.preview.path);
        el.previewIcon.textContent = typeof getFileIcon === 'function' ? getFileIcon(name) : '📄';
        el.previewName.textContent = name;
        el.previewName.title = name;
        const meta = [state.preview.path];
        if (item?.size !== null && item?.size !== undefined) meta.push(formatSize(item.size));
        el.previewPath.textContent = meta.join(' · ');
        el.downloadBtn.href = fileUrl(state.preview.path);
        el.downloadBtn.download = name;
        if (el.copyPathBtn) {
            el.copyPathBtn.title = `复制本地路径：${localPath(state.preview.path)}`;
        }
        if (el.explorerBtn) {
            el.explorerBtn.title = `在资源管理器中显示：${localPath(state.preview.path)}`;
        }

        const cat = categoryOf(state.preview.path);
        el.wrapBtn.hidden = !(cat === 'text' || cat === 'probe');
        el.wrapBtn.classList.toggle('active', state.preview.wrap);
        updateEditButtons();
    }

    function renderPreviewBody() {
        if (!state.preview.path) return;
        const path = state.preview.path;
        const cat = categoryOf(path);

        clearPreviewBody();
        el.body.classList.remove('media', 'pdf');
        el.previewStatus.textContent = '';
        el.previewStatus.hidden = true;

        if (cat === 'image') {
            renderImage(path);
        } else if (cat === 'pdf') {
            renderPdf(path);
        } else if (cat === 'html') {
            renderHtml(path);
        } else if (cat === 'audio' || cat === 'video') {
            renderAv(path, cat);
        } else {
            el.body.classList.remove('media');
            loadTextPreview(path);
        }
    }

    function mediaUrl(path) {
        const version = encodeURIComponent(state.preview.mtime || Date.now());
        return `${fileUrl(path)}&v=${version}`;
    }

    function renderImage(path) {
        el.body.classList.add('media');
        const wrap = document.createElement('div');
        wrap.className = 'preview-media';
        const link = document.createElement('a');
        link.href = fileUrl(path);
        link.target = '_blank';
        link.rel = 'noopener';
        const img = document.createElement('img');
        img.src = mediaUrl(path);
        img.alt = basename(path);
        link.appendChild(img);
        wrap.appendChild(link);
        el.body.appendChild(wrap);
        restorePreviewScroll();
    }

    function pdfAssetUrl(name) {
        return `/static/libs/pdfjs/${name}`;
    }

    function renderPdf(path) {
        el.body.classList.remove('pdf');
        el.body.classList.add('media');
        el.body.textContent = '';

        const fileAbs = new URL(fileUrl(path), window.location.href).href;
        const frame = document.createElement('iframe');
        frame.className = 'preview-pdf';
        frame.title = basename(path);
        frame.src = `${pdfAssetUrl('web/viewer.html')}?file=${encodeURIComponent(fileAbs)}&locale=zh-CN`;
        el.body.appendChild(frame);
    }

    function renderHtml(path) {
        el.body.classList.add('media');
        const frame = document.createElement('iframe');
        frame.className = 'preview-html';
        frame.title = basename(path);
        frame.src = workspaceFileUrl(path, state.preview.mtime);
        // 隔离渲染：脚本可运行，但处于 opaque origin，拿不到父页面/同源存储；
        // 表单、弹窗与顶层导航均被 sandbox 禁用。全屏需显式 allowfullscreen，
        // 否则 Fullscreen API 在 iframe 内直接返回 false（课件“全屏”无反应）。
        frame.setAttribute('sandbox', 'allow-scripts');
        frame.setAttribute('allowfullscreen', '');
        frame.setAttribute('allow', 'fullscreen');
        frame.referrerPolicy = 'no-referrer';
        el.body.appendChild(frame);
    }

    function renderAv(path, kind) {
        el.body.classList.add('media');
        const wrap = document.createElement('div');
        wrap.className = 'preview-av';
        const media = document.createElement(kind === 'audio' ? 'audio' : 'video');
        media.controls = true;
        media.preload = 'metadata';
        media.src = mediaUrl(path);
        wrap.appendChild(media);
        el.body.appendChild(wrap);
    }

    function renderUnsupported(path, reason) {
        el.body.classList.remove('media');
        el.body.textContent = '';
        const box = document.createElement('div');
        box.className = 'preview-empty';
        const icon = document.createElement('div');
        icon.className = 'preview-big-icon';
        icon.textContent = '📄';
        const title = document.createElement('div');
        title.textContent = reason || '此文件类型不支持预览';
        const meta = document.createElement('div');
        const item = findItem(path);
        meta.className = 'preview-meta';
        meta.textContent = item?.size !== null && item?.size !== undefined
            ? `${path} · ${formatSize(item.size)}`
            : path;
        const link = document.createElement('a');
        link.className = 'btn btn-small';
        link.href = fileUrl(path);
        link.download = basename(path);
        link.textContent = '下载文件';
        box.appendChild(icon);
        box.appendChild(title);
        box.appendChild(meta);
        box.appendChild(link);
        el.body.appendChild(box);
    }

    async function loadTextPreview(path, opts = {}) {
        const token = ++state.preview.requestToken;
        const auto = !!opts.auto;
        // 自动刷新时保留旧内容，等确认文件确实变了再重渲染，避免每次工具调用都闪一下「加载中」
        if (!auto) {
            clearPreviewBody();
            const loading = document.createElement('div');
            loading.className = 'preview-empty';
            loading.textContent = '加载中…';
            el.body.appendChild(loading);
        }

        try {
            const res = await fetch(previewUrl(path, auto ? state.preview.mtimeNs : ''));
            if (!res.ok) {
                let detail = `HTTP ${res.status}`;
                try {
                    const data = await res.json();
                    if (data && data.detail) detail = data.detail;
                } catch (e) { /* ignore */ }
                throw new Error(detail);
            }
            const data = await res.json();
            if (token !== state.preview.requestToken || state.preview.path !== path) return;
            if (data.unchanged) return;
            state.preview.mtime = data.mtime;
            state.preview.mtimeNs = data.mtime_ns ?? null;
            state.preview.size = data.size ?? null;
            state.preview.encoding = data.encoding ?? null;
            state.preview.truncated = !!data.truncated;
            state.preview.content = data.content;
            if (state.preview.editing && !state.preview.dirty) {
                state.preview.baselineMtimeNs = state.preview.mtimeNs;
                state.preview.baselineSize = state.preview.size;
            }
            renderTextData(data, path);
        } catch (err) {
            if (token !== state.preview.requestToken) return;
            state.preview.content = null;
            updateEditButtons();
            renderPreviewError(err.message || '加载失败');
        }
    }

    function renderTextData(data, path) {
        // 实时编辑中：自动刷新保留编辑器实例，只同步磁盘内容
        if (state.preview.editing && state.preview.live && data.kind !== 'binary' && !data.truncated) {
            const meta = [
                path,
                formatSize(data.size ?? 0),
                String(data.encoding || 'utf-8').toUpperCase(),
            ];
            el.previewPath.textContent = meta.join(' · ');
            const normalized = String(data.content ?? '').replace(/\r\n?/g, '\n');
            if (normalized !== state.preview.live.getValue()) {
                if (state.preview.dirty) showExternalChangeHint();
                else state.preview.live.setValue(normalized);
            }
            updateEditButtons();
            restorePreviewScroll();
            return;
        }

        clearPreviewBody();
        el.body.classList.remove('media');

        if (data.kind === 'binary') {
            el.wrapBtn.hidden = true;
            if (state.preview.editing) {
                exitEditingState();
                toast('文件已变为二进制，已退出编辑');
            }
            updateEditButtons();
            renderUnsupported(path, '二进制文件不支持预览');
            return;
        }

        const meta = [
            path,
            formatSize(data.size ?? 0),
            String(data.encoding || 'utf-8').toUpperCase(),
        ];
        el.previewPath.textContent = meta.join(' · ');

        if (data.truncated) {
            const notice = document.createElement('div');
            notice.className = 'preview-notice';
            notice.textContent = `文件较大（${formatSize(data.size ?? 0)}），仅显示前 512 KB。下载查看完整内容。`;
            el.body.appendChild(notice);
        }

        if (!data.content) {
            if (state.preview.editing) {
                // 编辑态下文件变空：保持可编辑
                if (canLiveEdit()) {
                    el.body.classList.add('has-live');
                    mountLiveEditor();
                } else if (!mountCodeView('', path, { editable: true })) {
                    exitEditingState();
                }
                updateEditButtons();
                restorePreviewScroll();
                return;
            }
            const empty = document.createElement('div');
            empty.className = 'preview-empty';
            empty.textContent = '空文件';
            el.body.appendChild(empty);
            return;
        }

        if (state.preview.editing && !canEditCurrent()) {
            // 自动重载后发现文件已不可编辑（截断/非 UTF-8 等）：退出编辑
            exitEditingState();
            toast('文件已不可编辑，已退出编辑');
        }

        if (state.preview.editing) {
            if (!mountCodeView(data.content, path, { editable: true })) exitEditingState();
        } else if (categoryOf(path) === 'markdown') {
            el.body.classList.remove('media');
            el.wrapBtn.hidden = true;
            const body = document.createElement('div');
            body.className = 'preview-md';
            // .mmd 是纯 Mermaid 源码：包成 ```mermaid 代码块交给 renderMarkdown，
            // 复用 .md 里 mermaid 图表的渲染链路。
            const source = extOf(basename(path)) === 'mmd'
                ? '```mermaid\n' + data.content + '\n```'
                : data.content;
            try {
                body.innerHTML = typeof renderMarkdownWithLinks === 'function'
                    ? renderMarkdownWithLinks(source)
                    : (typeof escapeHtml === 'function' ? escapeHtml(data.content) : '');
            } catch (e) {
                body.textContent = data.content;
            }
            el.body.appendChild(body);
            if (window.MathJax && window.MathJax.typesetPromise) {
                window.MathJax.typesetPromise([body]).catch(() => {});
            }
        } else {
            if (!mountCodeView(data.content, path)) {
                // 兜底：CM 包未加载时沿用纯文本 <pre>
                const pre = document.createElement('pre');
                pre.className = 'preview-code' + (state.preview.wrap ? ' wrap' : '');
                pre.tabIndex = 0;
                const code = document.createElement('code');
                code.textContent = data.content;
                pre.appendChild(code);
                el.body.appendChild(pre);
            }
        }

        updateEditButtons();
        restorePreviewScroll();
    }

    // ---------- CodeMirror 只读代码视图（行号 + 语法高亮 + 换行） ----------
    const CM_LANG_EXT = {
        py: 'python', pyw: 'python',
        java: 'java',
        c: 'cpp', h: 'cpp', cpp: 'cpp', cc: 'cpp', cxx: 'cpp', hpp: 'cpp', hh: 'cpp',
        js: 'javascript', mjs: 'javascript', cjs: 'javascript', jsx: 'javascript',
        ts: 'typescript', tsx: 'typescript',
        json: 'json', jsonl: 'json',
        yaml: 'yaml', yml: 'yaml',
        xml: 'xml',
        sql: 'sql',
        go: 'go',
        rs: 'rust',
        php: 'php',
        css: 'css', scss: 'css', less: 'css',
        md: 'markdown', markdown: 'markdown',
    };

    function cmLanguageFor(path) {
        const CM = window.CiliCodeMirror;
        if (!CM) return null;
        const ext = String(path).split('.').pop().toLowerCase();
        const name = CM_LANG_EXT[ext];
        if (!name) return null;
        if (name === 'typescript') return () => CM.languages.javascript({ typescript: true });
        return CM.languages[name] || null;
    }

    function isDarkTheme() {
        return document.documentElement.getAttribute('data-theme') === 'dark';
    }

    // 预览打开/关闭/选区变化时通知聊天区刷新附件 chip（无需聚焦输入框）
    let _editorContextNotifyTimer = null;
    function notifyEditorContextChanged() {
        clearTimeout(_editorContextNotifyTimer);
        _editorContextNotifyTimer = setTimeout(() => {
            window.dispatchEvent(new CustomEvent('cili:editor-context-changed'));
        }, 50);
    }

    function destroyCodeView() {
        if (state.preview.editor) {
            try { state.preview.editor.destroy(); } catch (e) { /* ignore */ }
            state.preview.editor = null;
        }
        state.preview.wrapCompartment = null;
        state.preview.themeCompartment = null;
        if (el && el.body) el.body.classList.remove('has-code');
    }

    function destroyLiveEditor() {
        if (state.preview.live) {
            try { state.preview.live.destroy(); } catch (e) { /* ignore */ }
            state.preview.live = null;
        }
        if (el && el.body) el.body.classList.remove('has-live');
    }

    function clearPreviewBody() {
        destroyCodeView();
        destroyLiveEditor();
        if (el && el.body) el.body.textContent = '';
    }

    function buildCmTheme(CM) {
        const dark = isDarkTheme();
        // 暗色下编辑器底色与预览面板一致（--bg-color），浅色维持代码底色
        const editorBg = dark ? 'var(--bg-color)' : 'var(--code-bg)';
        const base = CM.EditorView.theme({
            '&': { height: '100%', fontSize: '14px', backgroundColor: editorBg, color: 'var(--text-color)' },
            '.cm-scroller': { fontFamily: 'Consolas, "Courier New", monospace', lineHeight: '1.5' },
            '.cm-gutters': { fontSize: '14px', backgroundColor: editorBg, color: 'var(--text-light)', border: 'none' },
            '.cm-lineNumbers .cm-gutterElement': { paddingRight: '12px' },
            '.cm-content': { padding: '8px 0' },
        });
        if (!dark) {
            return [base, CM.syntaxHighlighting(CM.ciliLightHighlight)];
        }
        // 暗色：自定义 VS Code Dark+ 近似配色
        return [base, CM.syntaxHighlighting(CM.ciliDarkHighlight)];
    }

    // 挂载 CM 视图（默认只读；opts.editable=true 时为可编辑）；CM 包未加载返回 false
    function mountCodeView(content, path, opts = {}) {
        const CM = window.CiliCodeMirror;
        if (!CM) return false;
        const editable = !!opts.editable;
        el.body.classList.add('has-code');
        const wrapCompartment = new CM.Compartment();
        const themeCompartment = new CM.Compartment();
        const langFn = cmLanguageFor(path);
        const extensions = [
            CM.lineNumbers(),
            wrapCompartment.of(state.preview.wrap ? CM.EditorView.lineWrapping : []),
            themeCompartment.of(buildCmTheme(CM)),
        ];
        if (editable) {
            extensions.push(
                CM.history(),
                CM.keymap.of([...CM.defaultKeymap, ...CM.historyKeymap]),
                CM.drawSelection(),
                CM.highlightActiveLine(),
                CM.bracketMatching(),
                CM.indentOnInput(),
                CM.EditorView.updateListener.of((update) => {
                    if (update.docChanged) markDirty();
                }),
            );
        } else {
            extensions.push(
                CM.EditorState.readOnly.of(true),
                CM.EditorView.editable.of(false),
                CM.drawSelection(),  // 只读视图也保住选区高亮（失焦后仍可见）
            );
        }
        extensions.push(
            CM.EditorView.updateListener.of((update) => {
                if (update.selectionSet) notifyEditorContextChanged();
            })
        );
        if (langFn) extensions.push(langFn());
        const view = new CM.EditorView({ doc: content, extensions, parent: el.body });
        state.preview.editor = view;
        state.preview.wrapCompartment = wrapCompartment;
        state.preview.themeCompartment = themeCompartment;
        view.scrollDOM.addEventListener('scroll', () => {
            if (state.preview.editor !== view) return;
            state.preview.scrollTop = view.scrollDOM.scrollTop;
            clearTimeout(previewScrollTimer);
            previewScrollTimer = setTimeout(savePreviewState, 300);
        });
        notifyEditorContextChanged();
        return true;
    }

    // ---------- 编辑模式 ----------
    function canEditCurrent() {
        const cat = categoryOf(state.preview.path || '');
        if (!(cat === 'text' || cat === 'probe' || cat === 'markdown')) return false;
        if (state.preview.truncated) return false;
        const enc = String(state.preview.encoding || '').toLowerCase();
        if (enc && enc !== 'utf-8' && enc !== 'ascii') return false;
        if (state.preview.content == null) return false;
        return true;
    }

    function updateEditButtons() {
        if (!el || !el.editBtn) return;
        const editing = state.preview.editing;
        el.editBtn.hidden = editing || !canEditCurrent();
        el.saveBtn.hidden = !editing;
        el.cancelBtn.hidden = !editing;
        el.saveBtn.classList.toggle('dirty', !!state.preview.dirty);
        el.saveBtn.title = state.preview.dirty ? '保存（有未保存修改）' : '保存';
    }

    function markDirty() {
        if (!state.preview.editing || state.preview.dirty) return;
        state.preview.dirty = true;
        updateEditButtons();
    }

    function exitEditingState() {
        state.preview.editing = false;
        state.preview.dirty = false;
        destroyLiveEditor();
        clearExternalChangeHint();
        updateEditButtons();
    }

    function showExternalChangeHint() {
        if (!el || !el.previewStatus) return;
        el.previewStatus.textContent = '文件可能已在磁盘变更，保存时会检测冲突。';
        el.previewStatus.hidden = false;
    }

    function clearExternalChangeHint() {
        if (!el || !el.previewStatus) return;
        el.previewStatus.textContent = '';
        el.previewStatus.hidden = true;
    }

    function confirmDiscard() {
        if (!state.preview.editing || !state.preview.dirty) return true;
        return window.confirm('有未保存的修改，确定放弃？');
    }

    function previewTouches(path) {
        const p = state.preview.path;
        if (!p) return false;
        return p === path || p.startsWith(path + '/');
    }

    function canLiveEdit() {
        return categoryOf(state.preview.path || '') === 'markdown'
            && window.CiliMdLive && window.MDE && window.MDE.createLive
            && extOf(basename(state.preview.path || '')) !== 'mmd';
    }

    function mountLiveEditor() {
        const baseDir = state.preview.path.split('/').slice(0, -1).join('/');
        state.preview.live = window.CiliMdLive.create({
            container: el.body,
            content: state.preview.content ?? '',
            workspace: state.ws?.uuid || '',
            baseDir,
            onChange: markDirty,
            onToast: toast,
            onScroll: () => {
                if (!state.preview.live) return;
                state.preview.scrollTop = state.preview.live.getScrollTop();
                clearTimeout(previewScrollTimer);
                previewScrollTimer = setTimeout(savePreviewState, 300);
            },
        });
    }

    function startEditing() {
        if (state.preview.editing || !canEditCurrent()) return;
        const live = canLiveEdit();
        if (!live && !window.CiliCodeMirror) {
            toast('代码编辑器未加载，无法编辑');
            return;
        }
        state.preview.editing = true;
        state.preview.dirty = false;
        clearExternalChangeHint();
        state.preview.baselineMtimeNs = state.preview.mtimeNs;
        state.preview.baselineSize = state.preview.size;
        destroyCodeView();
        destroyLiveEditor();
        el.body.textContent = '';
        el.body.classList.remove('media', 'pdf');
        if (live) {
            el.body.classList.add('has-live');
            mountLiveEditor();
            el.wrapBtn.hidden = true;
            updateEditButtons();
            if (state.preview.live) state.preview.live.focus();
            return;
        }
        mountCodeView(state.preview.content ?? '', state.preview.path, { editable: true });
        el.wrapBtn.hidden = false;
        el.wrapBtn.classList.toggle('active', state.preview.wrap);
        updateEditButtons();
        if (state.preview.editor) state.preview.editor.focus();
    }

    function cancelEditing() {
        if (!state.preview.editing) return;
        if (state.preview.dirty && !window.confirm('放弃未保存的修改？')) return;
        if (state.preview.live) state.preview.scrollTop = state.preview.live.getScrollTop();
        exitEditingState();
        renderPreviewBody();
    }

    function applySaveSuccess(data, content) {
        if (data && data.mtime_ns != null) state.preview.baselineMtimeNs = data.mtime_ns;
        if (data && data.size != null) {
            state.preview.baselineSize = data.size;
            state.preview.size = data.size;
        }
        state.preview.mtimeNs = state.preview.baselineMtimeNs;
        if (content != null) state.preview.content = content;
        state.preview.truncated = false;
        state.preview.dirty = false;
        clearExternalChangeHint();
        if (state.preview.live && content != null) state.preview.live.setBaseline(content);
        updateEditButtons();
    }

    function readSaveDetail(payload) {
        if (!payload) return null;
        if (typeof payload.detail === 'string') return payload.detail;
        if (payload.detail && typeof payload.detail === 'object') return payload.detail.message || '文件已变更';
        return null;
    }

    function currentEditingContent() {
        if (state.preview.live) return state.preview.live.getValue();
        if (state.preview.editor) return state.preview.editor.state.doc.toString();
        return null;
    }

    async function saveEditing() {
        if (!state.preview.editing || !state.ws) return;
        const content = currentEditingContent();
        if (content === null) return;
        const body = {
            workspace_uuid: state.ws.uuid,
            path: state.preview.path,
            content,
            expected_mtime_ns: state.preview.baselineMtimeNs ?? undefined,
            expected_size: state.preview.baselineSize ?? undefined,
        };
        try {
            const res = await fetch('/api/files', {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            if (res.ok) {
                const data = await res.json();
                applySaveSuccess(data, content);
                toast('已保存');
                return;
            }
            let payload = null;
            try { payload = await res.json(); } catch (e) { /* ignore */ }
            if (res.status === 409) {
                const overwrite = window.confirm('文件已在磁盘上变更。\n确定：用当前内容覆盖\n取消：查看其它选项');
                if (overwrite) {
                    await forceSave(content);
                    return;
                }
                if (window.confirm('重新加载磁盘上的最新内容？\n确定：重新加载（放弃当前修改）\n取消：保留当前编辑')) {
                    exitEditingState();
                    reloadPreview({ preserveScroll: true, force: true });
                }
                return;
            }
            toast('保存失败：' + (readSaveDetail(payload) || `HTTP ${res.status}`));
        } catch (e) {
            toast('保存失败：' + (e.message || '网络错误'));
        }
    }

    async function forceSave(content) {
        if (!state.ws) return;
        try {
            const res = await fetch('/api/files', {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    workspace_uuid: state.ws.uuid,
                    path: state.preview.path,
                    content,
                }),
            });
            if (res.ok) {
                const data = await res.json();
                applySaveSuccess(data, content);
                toast('已覆盖保存');
            } else {
                let payload = null;
                try { payload = await res.json(); } catch (e) { /* ignore */ }
                toast('保存失败：' + (readSaveDetail(payload) || `HTTP ${res.status}`));
            }
        } catch (e) {
            toast('保存失败：' + (e.message || '网络错误'));
        }
    }

    function renderPreviewError(message) {
        el.body.textContent = '';
        const box = document.createElement('div');
        box.className = 'preview-error';
        const text = document.createElement('div');
        const raw = String(message || '加载失败');
        text.textContent = /not found/i.test(raw) ? '文件不存在或已被移动' : raw;
        const retry = document.createElement('button');
        retry.type = 'button';
        retry.className = 'btn btn-small';
        retry.textContent = '重试';
        retry.addEventListener('click', () => reloadPreview());
        box.appendChild(text);
        box.appendChild(retry);
        el.body.appendChild(box);
    }

    function restorePreviewScroll() {
        const target = state.preview.scrollTop || 0;
        requestAnimationFrame(() => {
            if (!el || !state.preview.open) return;
            if (state.preview.live) state.preview.live.setScrollTop(target);
            else if (state.preview.editor) state.preview.editor.scrollDOM.scrollTop = target;
            else el.body.scrollTop = target;
        });
    }

    function reloadPreview(opts = {}) {
        if (!state.preview.open || !state.preview.path) return;
        if (state.preview.editing) {
            if (state.preview.dirty) {
                if (opts.auto) {
                    showExternalChangeHint();
                    return;
                }
                if (!opts.force && !confirmDiscard()) return;
            }
            if (!opts.keepEditing) exitEditingState();
        }
        clearExternalChangeHint();
        if (opts.preserveScroll !== false) {
            state.preview.scrollTop = state.preview.live
                ? state.preview.live.getScrollTop()
                : state.preview.editor
                    ? state.preview.editor.scrollDOM.scrollTop
                    : el.body.scrollTop;
        }
        const cat = categoryOf(state.preview.path);
        if (cat === 'image' || cat === 'pdf' || cat === 'audio' || cat === 'video' || cat === 'html') {
            state.preview.mtime = Date.now();
            renderPreviewBody();
        } else {
            loadTextPreview(state.preview.path, { auto: !!opts.auto });
        }
    }

    function toggleWrap() {
        if (state.preview.live) return;
        state.preview.wrap = !state.preview.wrap;
        el.wrapBtn.classList.toggle('active', state.preview.wrap);
        const CM = window.CiliCodeMirror;
        if (state.preview.editor && state.preview.wrapCompartment && CM) {
            state.preview.editor.dispatch({
                effects: state.preview.wrapCompartment.reconfigure(
                    state.preview.wrap ? CM.EditorView.lineWrapping : []
                ),
            });
        } else {
            const pre = el.body.querySelector('.preview-code');
            if (pre) pre.classList.toggle('wrap', state.preview.wrap);
        }
        savePreviewState();
    }

    function restorePreview() {
        try {
            if (localStorage.getItem(KEYS.previewOpen) !== '1') return;
        } catch (e) {
            return;
        }
        const store = readJSON(KEYS.previewLast, {});
        const entry = store && store[state.ws.uuid];
        if (!entry || !entry.path) return;
        state.preview.wrap = !!entry.wrap;
        state.preview.scrollTop = Number(entry.scrollTop) || 0;
        openPreview(entry.path, { restore: true });
    }

    // ---------- 布局 ----------
    // 预览宽度上限 = 视口宽 − 侧栏 − 两条拖拽条 − 对话区最小宽度；窄屏覆盖层模式沿用视口比例
    function previewMaxWidth() {
        if (window.matchMedia('(max-width: 980px)').matches) {
            return Math.max(PREVIEW_MIN_WIDTH, Math.floor(window.innerWidth * 0.6));
        }
        const sidebar = document.querySelector('.sidebar');
        const sidebarHandle = document.querySelector('.sidebar-resize-handle');
        const sidebarWidth = sidebar ? sidebar.getBoundingClientRect().width : 0;
        const sidebarHandleWidth = sidebarHandle ? sidebarHandle.getBoundingClientRect().width : 0;
        const previewHandleWidth = el && el.previewHandle ? el.previewHandle.getBoundingClientRect().width : 0;
        const available = Math.floor(
            window.innerWidth - sidebarWidth - sidebarHandleWidth - previewHandleWidth - PREVIEW_MIN_CHAT_WIDTH
        );
        return Math.max(PREVIEW_MIN_WIDTH, available);
    }

    function applyPreviewWidth() {
        if (!el) return;
        const width = clamp(readNum(KEYS.previewWidth, PREVIEW_DEFAULT_WIDTH), PREVIEW_MIN_WIDTH, previewMaxWidth());
        el.pane.style.width = `${width}px`;
    }

    function sidebarBodyHeight() {
        const sidebar = document.querySelector('.sidebar');
        if (!sidebar) return 0;
        const header = sidebar.querySelector('.sidebar-header');
        const footer = sidebar.querySelector('.sidebar-footer');
        return Math.max(
            0,
            sidebar.clientHeight
                - (header ? header.offsetHeight : 0)
                - (footer ? footer.offsetHeight : 0)
                - 6
        );
    }

    function sessionsCollapsed() {
        return !!document.querySelector('.sessions-section.collapsed');
    }

    function applyFilesHeight() {
        if (!el) return;
        const collapsed = localStorage.getItem(KEYS.filesCollapsed) === '1';
        el.filesSection.classList.toggle('collapsed', collapsed);
        // 分隔条 B 现在是「工作流/文件」：会话折叠不应隐藏它；仅文件区折叠时隐藏
        el.hSplit.classList.toggle('hidden', collapsed);
        if (collapsed) {
            el.filesSection.style.flex = '';
            return;
        }
        if (sessionsCollapsed()) {
            // 会话与工作流分区折叠后由文件区吸收剩余高度
            el.filesSection.style.flex = '1 1 0';
            el.filesSection.style.minHeight = '0';
            return;
        }
        el.filesSection.style.minHeight = '';
        const bodyHeight = sidebarBodyHeight();
        let height = readNum(KEYS.filesHeight, 0);
        if (!height) height = Math.round(bodyHeight * 0.55);
        height = clamp(height, 140, Math.max(160, bodyHeight - 140));
        el.filesSection.style.flex = `0 0 ${height}px`;
    }

    function initFilesSplitter() {
        let startY = 0;
        let startHeight = 0;
        let dragging = false;

        el.hSplit.addEventListener('mousedown', (event) => {
            if (el.filesSection.classList.contains('collapsed')) return;
            event.preventDefault();
            dragging = true;
            startY = event.clientY;
            startHeight = el.filesSection.getBoundingClientRect().height;
            el.hSplit.classList.add('dragging');
            document.body.style.cursor = 'ns-resize';
            document.body.style.userSelect = 'none';
        });

        document.addEventListener('mousemove', (event) => {
            if (!dragging) return;
            const bodyHeight = sidebarBodyHeight();
            const height = clamp(
                startHeight - (event.clientY - startY),
                140,
                Math.max(160, bodyHeight - 140)
            );
            el.filesSection.style.flex = `0 0 ${height}px`;
        });

        document.addEventListener('mouseup', () => {
            if (!dragging) return;
            dragging = false;
            el.hSplit.classList.remove('dragging');
            document.body.style.cursor = '';
            document.body.style.userSelect = '';
            const height = Math.round(el.filesSection.getBoundingClientRect().height);
            try {
                localStorage.setItem(KEYS.filesHeight, String(height));
            } catch (e) { /* ignore */ }
        });

        el.hSplit.addEventListener('dblclick', () => {
            try {
                localStorage.removeItem(KEYS.filesHeight);
            } catch (e) { /* ignore */ }
            applyFilesHeight();
        });
    }

    function toggleFilesSection(force) {
        const collapsed = force === undefined
            ? !el.filesSection.classList.contains('collapsed')
            : !force;
        try {
            localStorage.setItem(KEYS.filesCollapsed, collapsed ? '1' : '0');
        } catch (e) { /* ignore */ }
        if (collapsed) {
            el.filesSection.classList.add('collapsed');
            el.hSplit.classList.toggle('hidden', true);
            el.filesSection.style.flex = '';
            el.filesSection.style.minHeight = '';
        } else {
            applyFilesHeight();
        }
    }

    function initPreviewResize() {
        let startX = 0;
        let startWidth = 0;
        let dragging = false;

        el.previewHandle.addEventListener('mousedown', (event) => {
            event.preventDefault();
            dragging = true;
            startX = event.clientX;
            startWidth = el.pane.getBoundingClientRect().width;
            el.previewHandle.classList.add('dragging');
            document.body.style.cursor = 'ew-resize';
            document.body.style.userSelect = 'none';
        });

        document.addEventListener('mousemove', (event) => {
            if (!dragging) return;
            const width = clamp(startWidth + (event.clientX - startX), PREVIEW_MIN_WIDTH, previewMaxWidth());
            el.pane.style.width = `${width}px`;
        });

        document.addEventListener('mouseup', () => {
            if (!dragging) return;
            dragging = false;
            el.previewHandle.classList.remove('dragging');
            document.body.style.cursor = '';
            document.body.style.userSelect = '';
            const width = Math.round(el.pane.getBoundingClientRect().width);
            try {
                localStorage.setItem(KEYS.previewWidth, String(width));
            } catch (e) { /* ignore */ }
        });

        el.previewHandle.addEventListener('dblclick', () => {
            el.pane.style.width = `${PREVIEW_DEFAULT_WIDTH}px`;
            try {
                localStorage.setItem(KEYS.previewWidth, String(PREVIEW_DEFAULT_WIDTH));
            } catch (e) { /* ignore */ }
        });
    }

    // ---------- 工作区与刷新 ----------
    function updateSectionState() {
        if (!el) return;
        const disabled = !state.ws;
        el.refreshBtn.disabled = disabled;
        el.collapseAllBtn.disabled = disabled;
        el.toggleBtn.disabled = disabled;
        if (el.searchBtn) el.searchBtn.disabled = disabled;
    }

    function setWorkspace(ws) {
        const uuid = ws?.uuid || null;
        const prevUuid = state.ws?.uuid || null;
        if (uuid && uuid === prevUuid && ws?.directory === state.ws?.directory) return;

        const first = !booted;
        booted = true;

        if (state.ws) {
            saveTreeState();
            savePreviewState();
        }

        state.token += 1;
        const token = state.token;
        state.ws = ws || null;
        const titleEl = document.getElementById('files-title');
        if (titleEl) {
            const directory = String(ws?.directory || '').replace(/[\\/]+$/, '');
            const dirName = directory ? directory.split(/[\\/]/).pop() : '';
            titleEl.textContent = dirName || '文件';
            titleEl.title = directory || '';
        }
        state.dirs.clear();
        state.inflight.clear();
        state.expanded.clear();
        state.selected = null;
        state.focusPath = null;
        state.rows = [];
        state.restoreScroll = null;
        state.preview.requestToken += 1;
        clearSearch(true);
        if (el && el.searchInput) el.searchInput.disabled = !state.ws;
        if (!state.ws && el && el.searchWrap && el.searchBtn) {
            el.searchWrap.hidden = true;
            el.searchBtn.classList.remove('active');
            el.searchBtn.setAttribute('aria-pressed', 'false');
        }

        const hadRetainedContext = !!state.preview.lastContext;
        state.preview.lastContext = null;
        state.preview.lastContextWs = null;
        if (state.preview.open && !first) {
            closePreview();
            if (!state.preview.open) state.preview.path = null;
        } else if (hadRetainedContext) {
            notifyEditorContextChanged();
        }

        updateSectionState();

        if (!state.ws) {
            render();
            return;
        }

        loadTreeState();
        render();

        loadDir('', { force: true }).then(() => {
            if (token !== state.token) return;
            restoreExpansion();
            if (first) restorePreview();
            render();
        });
    }

    async function refreshTree() {
        if (!state.ws) return;
        const token = state.token;
        const targets = new Set(['']);
        for (const dir of state.expanded) {
            if (state.dirs.get(dir)?.items) targets.add(dir);
        }
        await Promise.all(Array.from(targets).map((dir) => loadDir(dir, { force: true })));
        if (token !== state.token) return;
        if (state.search.query) {
            state.search.seq += 1;
            runSearch(state.search.query, state.search.seq);
        }
        render();
        if (state.preview.open) {
            reloadPreview({ preserveScroll: true, auto: true, keepEditing: true });
        }
    }

    // ---------- 文件搜索过滤 ----------
    function toggleSearch(force) {
        if (!el || !el.searchWrap || !el.searchBtn) return;
        const show = force === undefined ? el.searchWrap.hidden : force;
        el.searchWrap.hidden = !show;
        el.searchBtn.classList.toggle('active', show);
        el.searchBtn.setAttribute('aria-pressed', String(show));
        if (show) {
            el.searchInput.focus();
        } else {
            clearSearch();
        }
    }

    function clearSearch(silent) {
        const search = state.search;
        if (search.timer) clearTimeout(search.timer);
        search.timer = null;
        search.seq += 1;
        search.query = '';
        search.items = null;
        search.loading = false;
        search.error = null;
        search.truncated = false;
        if (el && el.searchInput) el.searchInput.value = '';
        if (!silent) render();
    }

    function applySearchQuery(value) {
        const query = String(value || '').trim();
        const search = state.search;
        if (search.timer) {
            clearTimeout(search.timer);
            search.timer = null;
        }
        if (!query) {
            clearSearch();
            return;
        }
        search.seq += 1;
        search.query = query;
        search.items = null;
        search.loading = true;
        search.error = null;
        search.truncated = false;
        render();
        const seq = search.seq;
        search.timer = setTimeout(() => runSearch(query, seq), 180);
    }

    async function runSearch(query, seq) {
        const search = state.search;
        search.timer = null;
        try {
            const url = `/api/files/search?workspace_uuid=${encodeURIComponent(state.ws?.uuid || '')}`
                + `&q=${encodeURIComponent(query)}&limit=200`;
            const res = await fetch(url);
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            const data = await res.json();
            if (seq !== search.seq) return;
            search.items = data.items || [];
            search.truncated = !!data.truncated;
            search.loading = false;
            search.error = null;
        } catch (err) {
            if (seq !== search.seq) return;
            search.items = [];
            search.loading = false;
            search.error = err.message || '搜索失败';
            search.truncated = false;
        }
        render();
    }

    function scheduleAutoRefresh() {
        if (!state.ws || !el) return;
        if (el.filesSection.classList.contains('collapsed') && !state.preview.open) return;
        clearTimeout(refreshTimer);
        refreshTimer = setTimeout(refreshTree, AUTO_REFRESH_MS);
    }

    // ---------- 初始化 ----------
    function init() {
        if (initialized) return;
        el = {
            tree: document.getElementById('file-tree'),
            treeStatus: document.getElementById('file-tree-status'),
            filesSection: document.getElementById('files-section'),
            hSplit: document.getElementById('sidebar-h-split'),
            toggleBtn: document.getElementById('files-toggle-btn'),
            searchBtn: document.getElementById('files-search-btn'),
            searchWrap: document.getElementById('file-search-wrap'),
            searchInput: document.getElementById('file-search-input'),
            collapseAllBtn: document.getElementById('files-collapse-all-btn'),
            refreshBtn: document.getElementById('files-refresh-btn'),
            pane: document.getElementById('preview-pane'),
            previewHandle: document.getElementById('preview-resize-handle'),
            previewIcon: document.getElementById('preview-file-icon'),
            previewName: document.getElementById('preview-name'),
            previewPath: document.getElementById('preview-path'),
            body: document.getElementById('preview-body'),
            previewStatus: document.getElementById('preview-status'),
            editBtn: document.getElementById('preview-edit-btn'),
            saveBtn: document.getElementById('preview-save-btn'),
            cancelBtn: document.getElementById('preview-cancel-btn'),
            wrapBtn: document.getElementById('preview-wrap-btn'),
            maximizeBtn: document.getElementById('preview-maximize-btn'),
            reloadBtn: document.getElementById('preview-reload-btn'),
            copyPathBtn: document.getElementById('preview-copy-path-btn'),
            explorerBtn: document.getElementById('preview-explorer-btn'),
            downloadBtn: document.getElementById('preview-download-btn'),
            closeBtn: document.getElementById('preview-close-btn'),
        };
        if (!el.tree || !el.pane) return;
        initialized = true;

        el.tree.addEventListener('click', onTreeClick);
        el.tree.addEventListener('contextmenu', onTreeContextMenu);
        el.tree.addEventListener('keydown', onTreeKeyDown);
        el.tree.addEventListener('scroll', () => {
            clearTimeout(treeScrollTimer);
            treeScrollTimer = setTimeout(saveTreeState, 300);
        });

        el.toggleBtn.addEventListener('click', () => toggleFilesSection());
        el.collapseAllBtn.addEventListener('click', () => collapseTree());
        el.refreshBtn.addEventListener('click', () => refreshTree());
        if (el.searchBtn) {
            el.searchBtn.addEventListener('click', () => toggleSearch());
        }
        if (el.searchInput) {
            el.searchInput.addEventListener('input', () => applySearchQuery(el.searchInput.value));
            el.searchInput.addEventListener('keydown', (event) => {
                if (event.key === 'Escape') {
                    event.stopPropagation();
                    toggleSearch(false);
                }
            });
        }

        el.editBtn.addEventListener('click', startEditing);
        el.saveBtn.addEventListener('click', saveEditing);
        el.cancelBtn.addEventListener('click', cancelEditing);
        el.closeBtn.addEventListener('click', closePreview);
        el.reloadBtn.addEventListener('click', () => reloadPreview({ preserveScroll: true }));
        if (el.copyPathBtn) el.copyPathBtn.addEventListener('click', copyPreviewLocalPath);
        if (el.explorerBtn) {
            el.explorerBtn.addEventListener('click', () => {
                if (state.preview.path) openInExplorer(state.preview.path);
            });
        }
        el.wrapBtn.addEventListener('click', toggleWrap);
        el.maximizeBtn.addEventListener('click', () => setMaximized(!isMaximized()));
        el.pane.addEventListener('keydown', (event) => {
            if (state.preview.editing) return;  // 编辑态按键由 document 监听处理
            if (event.key === 'Escape') {
                if (isMaximized()) setMaximized(false);
                else closePreview();
            }
        });
        document.addEventListener('keydown', (event) => {
            if (!state.preview.editing) return;
            if ((event.ctrlKey || event.metaKey) && (event.key === 's' || event.key === 'S')) {
                event.preventDefault();
                saveEditing();
            } else if (event.key === 'Escape') {
                if (state.preview.live && state.preview.live.containsFocus()) return;
                event.preventDefault();
                cancelEditing();
            }
        });
        // 主题切换时重配 CM 主题（保留光标与滚动，不重建视图）
        new MutationObserver(() => {
            const CM = window.CiliCodeMirror;
            if (!state.preview.editor || !state.preview.themeCompartment || !CM) return;
            state.preview.editor.dispatch({
                effects: state.preview.themeCompartment.reconfigure(buildCmTheme(CM)),
            });
        }).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
        el.body.addEventListener('scroll', () => {
            state.preview.scrollTop = el.body.scrollTop;
            clearTimeout(previewScrollTimer);
            previewScrollTimer = setTimeout(savePreviewState, 300);
        });

        document.addEventListener('mousedown', (event) => {
            if (ctxMenu && !ctxMenu.contains(event.target)) closeContextMenu();
        });
        document.addEventListener('keydown', (event) => {
            if (event.key === 'Escape') closeContextMenu();
        });
        window.addEventListener('scroll', closeContextMenu, true);

        window.addEventListener('resize', () => {
            applyPreviewWidth();
            if (!el.filesSection.classList.contains('collapsed')) applyFilesHeight();
        });

        window.addEventListener('cili:turn-complete', scheduleAutoRefresh);
        window.addEventListener('cili:files-changed', scheduleAutoRefresh);

        initFilesSplitter();
        initPreviewResize();
        applyFilesHeight();
        updateSectionState();
        render();
    }

    document.addEventListener('DOMContentLoaded', init);

    // 供聊天发送时采集"当前文件 + 选区"（1-based 行；单独光标不采集）
    function getEditorContext() {
        if (!state.preview.open || !state.preview.path) {
            // 关闭预览后保留最后上下文（同一工作区内），直到用户移除或发送
            const uuid = state.ws?.uuid || null;
            if (state.preview.lastContext && state.preview.lastContextWs === uuid) {
                return state.preview.lastContext;
            }
            return null;
        }
        let selection = null;
        const editor = state.preview.editor;
        if (editor && window.CiliCodeMirror) {
            const sel = editor.state.selection.main;
            if (sel && sel.from !== sel.to) {
                const doc = editor.state.doc;
                let startLine = doc.lineAt(sel.from).number;
                let endLine = doc.lineAt(sel.to).number;
                // 选区结束在行首时，实际末行回退一行
                if (sel.to === doc.lineAt(sel.to).from && endLine > startLine) endLine -= 1;
                let text = doc.sliceString(sel.from, sel.to);
                if (text.length > 4000) text = text.slice(0, 4000) + '\n...(selection truncated)';
                selection = { startLine, endLine, text };
            }
        }
        return { path: state.preview.path, selection };
    }

    return {
        setWorkspace,
        refresh: refreshTree,
        openPreview,
        getEditorContext,
        relayout: applyFilesHeight,
    };
})();

window.FileTree = FileTree;
