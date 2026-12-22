/* workflow-pane.js — 侧栏工作流条目（与会话合并渲染）+ 中间栏工作流面板 + 聊天双标签 */
(function () {
    'use strict';

    const KEYS = {
        paneWidth: 'cili_workflows_pane_width',
    };
    const PANE_DEFAULT_WIDTH = 380;
    const PANE_MIN_WIDTH = 260;
    const PANE_MIN_CHAT_WIDTH = 320;

    const state = {
        workspaceUuid: '',
        workflows: [],
        currentWorkflowId: '',
        currentWorkflow: null,
        currentState: null,
        polling: null,
        bound: false,
        dragIndex: -1,
    };

    const $ = (id) => document.getElementById(id);

    const PLACEHOLDER_DEFAULT = '输入消息... (Shift+Enter 换行, Ctrl+V 粘贴文件)';
    const PLACEHOLDER_EDIT = '告诉 AI 如何修改工作流…';

    function setComposerPlaceholder(text) {
        try {
            if (chatInput) chatInput.placeholder = text;
        } catch (e) { /* ignore */ }
    }

    function esc(value) {
        if (typeof escapeHtml === 'function') return escapeHtml(String(value == null ? '' : value));
        return String(value == null ? '' : value).replace(/[&<>"']/g, (c) => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
        }[c]));
    }

    function fileViewUrl(path) {
        return `/v/${encodeURIComponent(state.workspaceUuid)}?path=${encodeURIComponent(path)}`;
    }


    function toast(text) {
        if (typeof showToast === 'function') showToast(text);
        else console.log(text);
    }

    function ws() { return encodeURIComponent(state.workspaceUuid); }

    function workflowStatus(item) {
        return (item && item.state && item.state.status) || 'idle';
    }

    const ICONS = {
        idle: '○', running: '●', done: '✓', completed: '✓',
        failed: '✕', stopped: '◼', interrupted: '⚠', pending: '○',
        blocked: '⚠',
    };

    function icon(status) { return ICONS[status] || '○'; }
    function iconClass(status) { return 'wf-status-' + (status || 'pending'); }

    // ── 初始化 ─────────────────────────────────────────────

    function init(workspaceUuid) {
        if (state.workspaceUuid === workspaceUuid && state.bound) {
            loadWorkflows();
            return;
        }
        reset(true);
        state.workspaceUuid = workspaceUuid || '';
        bindOnce();
        loadWorkflows();
    }

    function reset(keepWorkspace) {
        stopPolling();
        state.workflows = [];
        state.currentWorkflowId = '';
        state.currentWorkflow = null;
        state.currentState = null;
        if (!keepWorkspace) state.workspaceUuid = '';
        close();
    }

    function bindOnce() {
        if (state.bound) return;
        state.bound = true;

        window.addEventListener('cili:turn-complete', (event) => {
            const sid = event.detail?.session_id || '';
            onTurnComplete(sid);
        });

        initPaneResize();
    }

    // ── 工作流面板宽度（竖向分隔条） ─────────────────────────

    function readPaneWidth() {
        try {
            const value = parseInt(localStorage.getItem(KEYS.paneWidth) || '', 10);
            if (value > 0) return value;
        } catch (e) { /* ignore */ }
        return PANE_DEFAULT_WIDTH;
    }

    function paneMaxWidth() {
        const sidebar = document.querySelector('.sidebar');
        const sidebarHandle = document.querySelector('.sidebar-resize-handle');
        const sidebarWidth = sidebar ? sidebar.getBoundingClientRect().width : 0;
        const sidebarHandleWidth = sidebarHandle ? sidebarHandle.getBoundingClientRect().width : 0;
        const handle = $('workflow-resize-handle');
        const handleWidth = handle ? handle.getBoundingClientRect().width : 0;
        const available = Math.floor(window.innerWidth - sidebarWidth -
            sidebarHandleWidth - handleWidth - PANE_MIN_CHAT_WIDTH);
        return Math.max(PANE_MIN_WIDTH, available);
    }

    function clampPaneWidth(width) {
        return Math.max(PANE_MIN_WIDTH, Math.min(width, paneMaxWidth()));
    }

    function applyPaneWidth() {
        const pane = $('workflow-pane');
        if (!pane) return;
        pane.style.width = clampPaneWidth(readPaneWidth()) + 'px';
    }

    function initPaneResize() {
        const handle = $('workflow-resize-handle');
        const pane = $('workflow-pane');
        if (!handle || !pane) return;
        let dragging = false;
        let startX = 0;
        let startWidth = 0;

        handle.addEventListener('mousedown', (event) => {
            if (pane.hidden) return;
            event.preventDefault();
            dragging = true;
            startX = event.clientX;
            startWidth = pane.getBoundingClientRect().width;
            handle.classList.add('dragging');
            document.body.style.cursor = 'ew-resize';
            document.body.style.userSelect = 'none';
        });
        document.addEventListener('mousemove', (event) => {
            if (!dragging) return;
            pane.style.width = clampPaneWidth(startWidth + (event.clientX - startX)) + 'px';
        });
        document.addEventListener('mouseup', () => {
            if (!dragging) return;
            dragging = false;
            handle.classList.remove('dragging');
            document.body.style.cursor = '';
            document.body.style.userSelect = '';
            const width = Math.round(pane.getBoundingClientRect().width);
            try { localStorage.setItem(KEYS.paneWidth, String(width)); } catch (e) { /* ignore */ }
        });
        handle.addEventListener('dblclick', () => {
            pane.style.width = `${PANE_DEFAULT_WIDTH}px`;
            try { localStorage.setItem(KEYS.paneWidth, String(PANE_DEFAULT_WIDTH)); } catch (e) { /* ignore */ }
        });
        window.addEventListener('resize', () => {
            if (!pane.hidden) applyPaneWidth();
        });
    }

    // ── 工作流列表 ───────────────────────────────────────────

    async function loadWorkflows() {
        if (!state.workspaceUuid) return;
        try {
            const data = await apiFetch(`/api/workspaces/${ws()}/workflows`);
            state.workflows = data.workflows || [];
        } catch (error) {
            console.warn('load workflows failed', error);
            state.workflows = [];
        }
        renderSidebar();
        const running = state.workflows.some((item) => workflowStatus(item) === 'running');
        if (running) startPolling(); else stopPolling();
    }

    function workflowName(item) { return (item.workflow && item.workflow.name) || '未命名工作流'; }

    function progressText(item) {
        const st = item.state || {};
        const total = (item.workflow?.steps || []).length;
        if (st.status === 'running') return `${Math.min(total, (st.current_index || 0) + 1)}/${total}`;
        return '';
    }

    // 会话与工作流共用一个列表容器：渲染交给 app.js 的合并渲染器
    function renderSidebar() {
        if (typeof window.renderSidebarList === 'function') window.renderSidebarList();
    }

    // 供合并渲染器读取的侧栏条目（会话/工作流按 updated_at 混排）
    function getSidebarEntries() {
        return state.workflows.map((item) => {
            const owner = (item.workflow && item.workflow.owner) || {};
            return {
                id: item.workflow.id,
                name: workflowName(item),
                hidden: !!item.workflow.hidden,
                status: workflowStatus(item),
                progress: progressText(item),
                updated_at: item.workflow.updated_at || '',
                owner_mine: owner.owner_mine,
                owner_label: owner.owner_user_label || owner.owner_node_name
                    || owner.owner_node_id || '',
            };
        });
    }

    function ownerMine(workflow) {
        const owner = (workflow && workflow.owner) || {};
        return owner.owner_mine !== false;   // 未归属/自己 = 可修改
    }

    async function setHidden(workflowId, hidden) {
        try {
            await apiFetch(`/api/workspaces/${ws()}/workflows/${workflowId}/hidden`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ hidden }),
            });
            await loadWorkflows();
        } catch (error) { toast('操作失败：' + error.message); }
    }

    async function exportWorkflow(workflowId) {
        try {
            const data = await apiFetch(`/api/workspaces/${ws()}/workflows/${workflowId}`);
            const wf = data.workflow || {};
            const portable = {
                format: 'cili-workflow',
                version: 3,
                exported_at: new Date().toISOString(),
                workflow: {
                    version: 3,
                    name: wf.name || 'workflow',
                    description: wf.description || '',
                    inputs: wf.inputs || {},
                    steps: wf.steps || [],
                },
            };
            const blob = new Blob([JSON.stringify(portable, null, 2)],
                                  { type: 'application/json' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `${String(wf.name || 'workflow').replace(/[<>:"/\|?*]/g, '_')}.json`;
            document.body.appendChild(a);
            a.click();
            a.remove();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
            toast('工作流已导出');
        } catch (error) {
            toast('导出失败：' + (error.message || '未知错误'));
        }
    }

    async function importWorkflowFile(file) {
        try {
            const text = await file.text();
            const data = JSON.parse(text);
            const src = data && data.workflow ? data.workflow : data;
            if (!src || typeof src !== 'object' || !src.name
                    || !Array.isArray(src.steps) || !src.steps.length) {
                throw new Error('不是有效的工作流文件');
            }
            const created = await apiFetch(`/api/workspaces/${ws()}/workflows`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    version: 3,
                    name: src.name,
                    description: src.description || '',
                    inputs: src.inputs || {},
                    steps: src.steps,
                }),
            });
            const workflow = created.workflow || {};
            toast(`已导入工作流「${workflow.name || src.name}」`);
            await loadWorkflows();
            if (workflow.id) await openWorkflowById(workflow.id);
        } catch (error) {
            toast('导入失败：' + (error.message || '未知错误'));
        }
    }

    async function deleteWorkflow(workflowId) {
        const item = state.workflows.find((entry) => entry.workflow.id === workflowId);
        const name = item ? workflowName(item) : workflowId;
        if (!confirm(`删除工作流「${name}」？将彻底删除定义、脚本、运行记录、工作区产物目录及关联会话（含面板对话与步骤会话）。此操作不可恢复。`)) return;
        try {
            await apiFetch(`/api/workspaces/${ws()}/workflows/${workflowId}`, { method: 'DELETE' });
            const panel = currentSession && currentSession.metadata && currentSession.metadata.workflow_panel;
            const boundSessionId = panel && String(panel.workflow_id || '') === workflowId
                ? currentSession.session_id : '';
            if (state.currentWorkflowId === workflowId) close();
            if (boundSessionId && typeof handleSessionChanged === 'function') {
                // 服务端已物理删除面板会话；SSE 事件可能稍后才到，先立即清空当前视图
                handleSessionChanged({ session_id: boundSessionId, action: 'deleted' });
            }
            await loadWorkflows();
        } catch (error) {
            toast('删除失败：' + error.message);
        }
    }

    // ── 打开工作流 / 会话 ────────────────────────────────────

    async function newWorkflow() {
        if (!state.workspaceUuid) return;
        try {
            // 后端先落一个空草稿并绑定面板会话，避免「对话里创建后再刷新/选中」。
            const data = await apiFetch(`/api/workspaces/${ws()}/workflows/panel-sessions`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: '{}',
            });
            if (data.session_id) await loadSession(data.session_id);
            if (data.workflow_id) await open(data.workflow_id);
            await loadWorkflows();
        } catch (error) { toast('新建工作流失败：' + error.message); }
    }

    function openSessionInNewWindow(sessionId) {
        // 与「分享会话」一致：打开只读分享页，而不是完整应用窗口
        const url = `${window.location.origin}/s/${state.workspaceUuid}/${sessionId}`;
        window.open(url, '_blank', 'noopener,noreferrer');
    }

    async function openWorkflowById(workflowId) {
        if (!state.workspaceUuid) return;
        try {
            const data = await apiFetch(`/api/workspaces/${ws()}/workflows/panel-sessions`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ workflow_id: workflowId }),
            });
            if (data.session_id) await loadSession(data.session_id);
        } catch (error) { toast('打开工作流失败：' + error.message); }
    }

    async function openForSession(session) {
        const metadata = session?.metadata || {};
        if (metadata.workflow_panel) {
            const workflowId = String(metadata.workflow_panel.workflow_id || '');
            if (workflowId) await open(workflowId);
            else openNew();
            return;
        }
        close();
    }

    async function open(workflowId) {
        state.currentWorkflowId = workflowId;
        try {
            const data = await apiFetch(`/api/workspaces/${ws()}/workflows/${workflowId}`);
            state.currentWorkflow = data.workflow;
            state.currentState = data.state;
            showPane();
            setComposerPlaceholder(ownerMine(data.workflow) ? PLACEHOLDER_EDIT
                : '这是他人的工作流，可复制后再修改…');
            renderPanel();
            renderSidebar();
            // 空会话欢迎块：工作流数据到位后示例可带上具体步骤名
            try {
                const meta = (typeof currentSession !== 'undefined'
                    && currentSession && currentSession.metadata) || {};
                const boundId = (meta.workflow_panel && meta.workflow_panel.workflow_id) || '';
                if (boundId === workflowId && typeof newSessionWelcomeHtml === 'function'
                        && typeof chatMessages !== 'undefined'
                        && chatMessages.querySelector('.welcome-message')) {
                    chatMessages.innerHTML = newSessionWelcomeHtml();
                }
            } catch (e) { /* ignore */ }
            if (state.currentState?.status === 'running') startPolling();
            if (typeof updateComposerButtons === 'function') updateComposerButtons();
        } catch (error) {
            state.currentWorkflowId = '';
            state.currentWorkflow = null;
            state.currentState = null;
            showPane();
            const cards = $('wf-cards');
            if (cards) cards.innerHTML = `<div class="wf-sidebar-empty">工作流已不存在或加载失败：${esc(error.message)}</div>`;
            renderSidebar();
            if (typeof updateComposerButtons === 'function') updateComposerButtons();
        }
    }

    function openNew() {
        state.currentWorkflowId = '';
        state.currentWorkflow = null;
        state.currentState = null;
        showPane();
        setComposerPlaceholder('请点击新建工作流，创建一个工作流后继续');
        const title = $('wf-workflow-title');
        if (title) title.textContent = '新建工作流';
        const badge = $('wf-workflow-badge');
        if (badge) badge.hidden = true;
        const progress = $('wf-progress-text');
        if (progress) progress.hidden = true;
        const actions = $('wf-workflow-actions');
        if (actions) actions.innerHTML = '';
        const cards = $('wf-cards');
        if (cards) {
            cards.innerHTML = '<div class="wf-sidebar-empty">请点击新建工作流，创建一个工作流后继续。</div>';
        }
        renderSidebar();
        if (typeof updateComposerButtons === 'function') updateComposerButtons();
    }

    function showPane() {
        const pane = $('workflow-pane');
        if (pane) pane.hidden = false;
        const handle = $('workflow-resize-handle');
        if (handle) handle.hidden = false;
        applyPaneWidth();
        const preview = $('preview-pane');
        if (preview && !preview.hidden) {
            state.previewWasOpen = true;
            try {
                const ctx = window.FileTree?.getEditorContext?.();
                state.previewPath = (ctx && ctx.path) || '';
            } catch (e) { state.previewPath = ''; }
            preview.hidden = true;
        }
    }

    function close(restorePreview = true) {
        const pane = $('workflow-pane');
        if (pane) pane.hidden = true;
        const handle = $('workflow-resize-handle');
        if (handle) handle.hidden = true;
        setComposerPlaceholder(PLACEHOLDER_DEFAULT);
        const preview = $('preview-pane');
        if (restorePreview && preview && state.previewWasOpen) {
            state.previewWasOpen = false;
            const path = state.previewPath;
            state.previewPath = '';
            if (path && window.FileTree?.openPreview) {
                try { FileTree.openPreview(path, { restore: true }); } catch (e) { /* ignore */ }
            }
        }
        state.currentWorkflowId = '';
        state.currentWorkflow = null;
        state.currentState = null;
        renderSidebar();
    }

    // ── 运行 / 停止 ────────────────────────────────────────

    async function launchRun(workflowId, inputs, clearSecrets) {
        // 编辑与运行共用同一个对话：运行开始时由后端插入一条 user 消息
        const body = { inputs: inputs || {} };
        if (Array.isArray(clearSecrets) && clearSecrets.length) {
            body.clear_secrets = clearSecrets;
        }
        await apiFetch(`/api/workspaces/${ws()}/workflows/${workflowId}/run`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        toast('已开始运行');
        await loadWorkflows();
        await open(workflowId);
        // 切到工作流对话（会话已由后端绑定），刷新后可见本次运行的 user 消息
        await openWorkflowById(workflowId);
    }

    async function startRunFor(workflowId) {
        if (!workflowId) return;
        let detail;
        try {
            detail = await apiFetch(`/api/workspaces/${ws()}/workflows/${workflowId}`);
        } catch (error) {
            toast('运行失败：' + error.message);
            return;
        }
        const workflow = detail.workflow || null;
        if (!workflow) {
            toast('工作流不存在或尚未加载');
            return;
        }
        if (state.currentWorkflowId === workflowId) {
            state.currentWorkflow = workflow;
            state.currentState = detail.state || state.currentState;
            renderPanel();
        }
        const st = detail.state || {};
        if (detail.is_running || st.status === 'running') {
            toast('工作流正在运行');
            return;
        }
        if (!(workflow.steps || []).length) {
            toast('工作流还没有步骤，请先在对话里描述需求');
            return;
        }
        const staticErrors = Array.isArray(detail.static_errors) ? detail.static_errors : [];
        if (staticErrors.length) {
            toast('无法运行：' + staticErrors.join('；'));
            return;
        }
        if (!inputFields(workflow.inputs).length) {
            try { await launchRun(workflowId, {}, []); }
            catch (error) { toast('运行失败：' + error.message); }
            return;
        }
        openRunForm(workflow, workflowId, { state: st }, detail.saved_secret_keys || []);
    }

    // 把 JSON Schema 表单定义展开成渲染用字段（与后端 input_fields 对应）。
    function inputFields(schema) {
        const props = (schema && schema.type === 'object' && schema.properties) || {};
        const required = new Set(Array.isArray(schema && schema.required) ? schema.required : []);
        return Object.keys(props).map((key) => {
            const prop = props[key] || {};
            let kind = 'text';
            let options = [];
            if (prop.type === 'string') {
                if (prop.format === 'textarea') kind = 'textarea';
                else if (prop.format === 'password' || prop.format === 'secret') kind = 'password';
                else if (prop.format === 'date') kind = 'date';
                else if (prop.format === 'date-time') kind = 'datetime';
                else if (Array.isArray(prop.enum)) { kind = 'select'; options = prop.enum; }
            } else if (prop.type === 'array') {
                kind = 'multi';
                options = (prop.items && prop.items.enum) || [];
            } else if (prop.type === 'boolean') {
                kind = 'boolean';
            } else if (prop.type === 'integer') {
                kind = 'integer';
            } else if (prop.type === 'number') {
                kind = 'number';
            }
            return {
                key,
                kind,
                options,
                label: prop.title || key,
                required: required.has(key),
                description: prop.description || '',
                hasDefault: Object.prototype.hasOwnProperty.call(prop, 'default'),
                defaultValue: prop.default,
            };
        });
    }

    function runFieldValue(field, last) {
        // 密码字段从不预填：上次 state 里只有掩码 ***，回填会把掩码当密码提交
        if (field.kind === 'password') return '';
        if (last && Object.prototype.hasOwnProperty.call(last, field.key)) {
            return last[field.key];
        }
        if (field.hasDefault) return field.defaultValue;
        if (field.kind === 'boolean') return false;
        if (field.kind === 'multi') return [];
        return '';
    }

    function renderRunField(field, last, savedSecretKeys) {
        const value = runFieldValue(field, last);
        const saved = new Set(savedSecretKeys || []);
        const isSaved = field.kind === 'password' && saved.has(field.key);
        const label = `${esc(field.label)}${field.required ? ' *' : ''}`;
        let hint = field.description
            ? `<div class="wf-edit-hint">${esc(field.description)}</div>` : '';
        if (isSaved) {
            hint += '<div class="wf-edit-hint wf-saved-hint">已保存，留空沿用已保存值</div>';
        }
        let input = '';
        if (field.kind === 'textarea') {
            input = `<textarea class="wf-run-input" data-key="${esc(field.key)}" rows="3">${esc(value)}</textarea>`;
        } else if (field.kind === 'password') {
            const placeholder = isSaved ? ' placeholder="已保存（留空沿用）"' : '';
            input = `<input type="password" class="wf-run-input" data-key="${esc(field.key)}" value="" maxlength="4000" autocomplete="new-password"${placeholder}>`;
            if (isSaved) {
                input += `<label class="wf-run-check wf-run-clear-row"><input type="checkbox" class="wf-run-clear" data-key="${esc(field.key)}"> 清除已保存值</label>`;
            }
        } else if (field.kind === 'date') {
            input = `<input type="date" class="wf-run-input" data-key="${esc(field.key)}" value="${esc(value)}">`;
        } else if (field.kind === 'datetime') {
            const local = typeof value === 'string' ? value.slice(0, 16) : '';
            const original = typeof value === 'string' && value
                ? ` data-original="${esc(value)}"` : '';
            input = `<input type="datetime-local" class="wf-run-input" data-key="${esc(field.key)}"${original} value="${esc(local)}">`;
        } else if (field.kind === 'select') {
            const options = ['<option value="">请选择</option>'].concat(
                field.options.map((opt) => `<option value="${esc(opt)}"${opt === value ? ' selected' : ''}>${esc(opt)}</option>`));
            input = `<select class="wf-run-input" data-key="${esc(field.key)}">${options.join('')}</select>`;
        } else if (field.kind === 'multi') {
            const picked = new Set(Array.isArray(value) ? value : []);
            const boxes = field.options.map((opt) =>
                `<label class="wf-run-check"><input type="checkbox" class="wf-run-multi" data-key="${esc(field.key)}" data-value="${esc(opt)}"${picked.has(opt) ? ' checked' : ''}> ${esc(opt)}</label>`);
            input = `<div class="wf-run-checks">${boxes.join('')}</div>`;
        } else if (field.kind === 'boolean') {
            input = `<label class="wf-run-check"><input type="checkbox" class="wf-run-bool" data-key="${esc(field.key)}"${value === true ? ' checked' : ''}> 是</label>`;
        } else if (field.kind === 'integer' || field.kind === 'number') {
            const step = field.kind === 'integer' ? ' step="1"' : ' step="any"';
            input = `<input type="number"${step} class="wf-run-input" data-key="${esc(field.key)}" value="${esc(value)}">`;
        } else {
            input = `<input type="text" class="wf-run-input" data-key="${esc(field.key)}" value="${esc(value)}" maxlength="4000">`;
        }
        return `<div class="wf-edit-field">${label}${hint}${input}</div>`;
    }

    function readRunField(modal, field) {
        if (field.kind === 'multi') {
            const boxes = modal.querySelectorAll(
                `.wf-run-multi[data-key="${CSS.escape(field.key)}"]:checked`);
            return Array.from(boxes).map((box) => box.dataset.value);
        }
        if (field.kind === 'boolean') {
            const box = modal.querySelector(`.wf-run-bool[data-key="${CSS.escape(field.key)}"]`);
            return !!(box && box.checked);
        }
        const input = modal.querySelector(`.wf-run-input[data-key="${CSS.escape(field.key)}"]`);
        const raw = input
            ? (field.kind === 'password' ? String(input.value) : String(input.value).trim())
            : '';
        if (!raw) return '';
        // datetime-local 只能显示到分钟；未改动时沿用原始完整值（保留秒/时区）。
        if (field.kind === 'datetime' && input
                && typeof input.dataset.original === 'string'
                && raw === input.dataset.original.slice(0, 16)) {
            return input.dataset.original;
        }
        if (field.kind === 'integer' || field.kind === 'number') {
            const num = Number(raw);
            if (!Number.isFinite(num) || (field.kind === 'integer' && !Number.isInteger(num))) {
                throw new Error(`「${field.label}」必须是${field.kind === 'integer' ? '整数' : '数字'}`);
            }
            return num;
        }
        return raw;
    }

    function collectRunForm(container, fields, savedSecretKeys) {
        const saved = new Set(savedSecretKeys || []);
        const values = Object.create(null);
        const clearSecrets = [];
        for (const field of fields) {
            const value = readRunField(container, field);
            const empty = value === '' || value === null
                || (Array.isArray(value) && value.length === 0);
            const clearBox = field.kind === 'password' && saved.has(field.key)
                ? container.querySelector(`.wf-run-clear[data-key="${CSS.escape(field.key)}"]`)
                : null;
            const clear = !!(clearBox && clearBox.checked);
            if (clear && !empty) {
                throw new Error(`「${field.label}」不能同时填写新值与清除`);
            }
            if (clear && field.required) {
                throw new Error(`「${field.label}」为必填项，不能清除，请填写新值`);
            }
            if (!empty) {
                if (field.kind === 'password') {
                    const raw = String(value);
                    if (raw === '***') {
                        throw new Error(`「${field.label}」不能提交掩码占位`);
                    }
                    if (raw.length < 4) {
                        throw new Error(`「${field.label}」至少需要 4 个字符`);
                    }
                }
                values[field.key] = value;
                continue;
            }
            if (clear) {
                clearSecrets.push(field.key);
                continue;
            }
            if (field.required && !(field.kind === 'password' && saved.has(field.key))) {
                throw new Error(`「${field.label}」不能为空`);
            }
        }
        return { values, clearSecrets };
    }

    function openRunForm(workflow, workflowId, item, savedSecretKeys) {
        const last = (state.currentWorkflowId === workflowId
            ? (state.currentState || {}).run_inputs
            : (item && item.state && item.state.run_inputs)) || {};
        const fields = inputFields(workflow.inputs);
        const saved = Array.isArray(savedSecretKeys) ? savedSecretKeys : [];
        const modal = document.createElement('div');
        modal.className = 'modal';
        modal.innerHTML = `
            <div class="modal-backdrop"></div>
            <div class="modal-content">
                <div class="modal-header">
                    <h2>运行工作流</h2>
                    <button type="button" class="modal-close" aria-label="关闭">×</button>
                </div>
                <div class="modal-body">
                    <div class="wf-edit-hint">「${esc(workflow.name)}」需要以下运行参数。敏感参数只保存在本机工作流运行配置，不会写入对话记录。</div>
                    <div class="wf-run-form">${fields.map((f) => renderRunField(f, last, saved)).join('')}</div>
                </div>
                <div class="modal-footer">
                    <span class="wf-edit-status"></span>
                    <span class="wf-edit-footer-actions">
                        <button type="button" class="btn wf-run-cancel">取消</button>
                        <button type="button" class="btn btn-primary wf-run-start">开始运行</button>
                    </span>
                </div>
            </div>`;
        const close = () => {
            modal.remove();
            document.removeEventListener('keydown', onKey);
        };
        const onKey = (event) => { if (event.key === 'Escape') close(); };
        document.addEventListener('keydown', onKey);
        modal.querySelector('.modal-backdrop').addEventListener('click', close);
        modal.querySelector('.modal-close').addEventListener('click', close);
        modal.querySelector('.wf-run-cancel').addEventListener('click', close);
        modal.querySelector('.wf-run-start').addEventListener('click', async () => {
            const status = modal.querySelector('.wf-edit-status');
            let collected;
            try {
                collected = collectRunForm(modal, fields, saved);
            } catch (error) {
                status.textContent = error.message;
                return;
            }
            const btn = modal.querySelector('.wf-run-start');
            btn.disabled = true;
            status.textContent = '启动中…';
            try {
                await launchRun(workflowId, collected.values, collected.clearSecrets);
                close();
            } catch (error) {
                btn.disabled = false;
                status.textContent = '运行失败：' + (error.message || '未知错误');
            }
        });
        document.body.appendChild(modal);
        const first = modal.querySelector('.wf-run-input');
        if (first) first.focus();
    }

    async function stopRunFor(workflowId) {
        try {
            await apiFetch(`/api/workspaces/${ws()}/workflows/${workflowId}/stop`, {
                method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
            });
            toast('已请求停止');
            loadWorkflows();
        } catch (error) { toast('停止失败：' + error.message); }
    }

    // ── 面板渲染 ───────────────────────────────────────────

    function statusLabel(status) {
        return {
            idle: '未运行', running: '运行中', completed: '已完成',
            pending: '等待', done: '完成', failed: '失败',
            stopped: '已停止', interrupted: '已中断', blocked: '受阻',
            outdated: '已过期',
        }[status] || status || '未运行';
    }

    function badgeClass(status) {
        if (status === 'completed') return 'ok';
        if (status === 'failed') return 'failed';
        if (status === 'running') return 'running';
        if (status === 'interrupted') return 'interrupted';
        return '';
    }

    function renderPanel() {
        const workflow = state.currentWorkflow;
        const st = state.currentState || {};
        if (!workflow) return;
        const title = $('wf-workflow-title');
        if (title) title.textContent = workflow.name || '工作流';
        const badge = $('wf-workflow-badge');
        if (badge) {
            badge.hidden = false;
            let badgeText = statusLabel(st.status);
            let cls = badgeClass(st.status);
            if (st.status === 'completed') {
                if (st.outcome === 'blocked') {
                    badgeText = '受阻';
                    cls = 'interrupted';
                } else if (st.outcome === 'partial') {
                    badgeText = '部分完成';
                    cls = 'interrupted';
                } else if (st.outcome === 'failed') {
                    badgeText = '失败';
                    cls = 'failed';
                } else if (st.outcome === 'stopped') {
                    badgeText = '已停止';
                    cls = '';
                }
            }
            badge.textContent = badgeText;
            badge.className = 'wf-badge ' + cls;
        }
        const progress = $('wf-progress-text');
        if (progress) {
            const total = workflow.steps.length;
            progress.hidden = st.status !== 'running';
            progress.textContent = st.status === 'running'
                ? `${Math.min(total, (st.current_index || 0) + 1)}/${total}` : '';
        }
        const actions = $('wf-workflow-actions');
        if (actions) {
            const canRun = (workflow.steps || []).length > 0;
            const mine = ownerMine(workflow);
            const runBtn = canRun
                ? '<button class="btn btn-small" data-act="run">运行</button>' : '';
            const resultBtn = st.results_dir && st.status !== 'running'
                ? '<button class="btn btn-small" data-act="results">结果</button>' : '';
            // 非创建者不能改/删，只能复制一份自己的
            const editBtn = mine
                ? '<button class="btn btn-small" data-act="edit-workflow">编辑</button>' : '';
            const deleteBtn = mine
                ? '<button class="btn btn-small btn-danger" data-act="delete">删除</button>' : '';
            const forkBtn = mine
                ? '' : '<button class="btn btn-small" data-act="fork">复制</button>';
            if (st.status === 'running') {
                actions.innerHTML = '<button class="btn btn-small" data-act="stop">停止</button>' +
                    editBtn + resultBtn + forkBtn + deleteBtn;
            } else {
                actions.innerHTML = runBtn + editBtn + resultBtn + forkBtn + deleteBtn;
            }
            actions.querySelectorAll('[data-act]').forEach((btn) => {
                btn.addEventListener('click', () => {
                    const act = btn.dataset.act;
                    if (act === 'run') startRunFor(workflow.id);
                    else if (act === 'stop') stopRunFor(workflow.id);
                    else if (act === 'edit-workflow') openWorkflowEdit(workflow);
                    else if (act === 'results') openResults();
                    else if (act === 'fork') forkWorkflow(workflow.id);
                    else if (act === 'delete') deleteWorkflow(workflow.id);
                });
            });
        }
        renderCards();
    }

    function indexMap(workflow) {
        const map = {};
        workflow.steps.forEach((step, index) => { map[step.id] = index; });
        return map;
    }

    function renderCards() {
        const container = $('wf-cards');
        const workflow = state.currentWorkflow;
        if (!container || !workflow) return;
        if (!workflow.steps.length) {
            container.innerHTML = '<div class="wf-sidebar-empty">描述你的目标，AI 会在对话里生成步骤。</div>';
            return;
        }
        const st = state.currentState || {};
        const items = st.items || {};
        const byId = indexMap(workflow);
        const canEdit = ownerMine(workflow);
        const execLabels = { script: '脚本', worker: 'worker', lite: 'lite' };
        container.innerHTML = workflow.steps.map((stepDef, index) => {
            const run = items[stepDef.id] || { status: 'pending' };
            const status = run.status || 'pending';
            const executor = stepDef.executor || run.executor || 'script';
            const execLabel = execLabels[executor] || executor;
            const sources = (stepDef.sources || []).map((sid) => {
                const i = byId[sid];
                const name = i === undefined ? sid : workflow.steps[i].name;
                return `<span class="wf-chip">${i === undefined ? '' : (i + 1) + ' '}${esc(name)}</span>`;
            }).join('') || '<span class="wf-chip">无前置</span>';
            const duration = run.duration_ms
                ? `<span>${Math.round(run.duration_ms / 1000)}s</span>` : '';
            const currentTool = status === 'running' && run.current_tool
                ? `<div class="wf-card-tool">当前：${esc(run.current_tool)}</div>` : '';
            const result = run.result || null;
            const stats = (run.stats && run.stats.status) ? run.stats : (stepDef.stats || {});
            let scriptLine = '';
            if (executor === 'script') {
                const statText = {
                    ok: '已注册',
                    unregistered: '未注册（需在对话中编写脚本并 register）',
                    unverified: '未验证（脚本或定义已改动，需重新 register）',
                    stale: '已失效（' + (stats.stale_reason || '需修复后重新 register') + '）',
                }[stats.status || 'unregistered'] || String(stats.status || '');
                scriptLine = `<div class="wf-card-meta">脚本：${esc(statText)}</div>`;
                if (stepDef.script_path) {
                    scriptLine += `<div class="wf-card-path" title="${esc(stepDef.script_path)}">${esc(stepDef.script_path)}</div>`;
                }
            }
            const outputs = Array.isArray(stepDef.outputs) ? stepDef.outputs : [];
            const outputsLine = outputs.length
                ? `<div class="wf-card-meta">输出键：${esc(outputs.join('、'))}</div>` : '';
            const timeoutLine = stepDef.timeout_seconds
                ? `<div class="wf-card-meta">超时：${Math.round(Number(stepDef.timeout_seconds))}s</div>` : '';
            const summaryText = run.summary || (result && result.summary) || '';
            const summaryLine = summaryText
                ? `<div class="wf-card-summary">${esc(summaryText)}</div>` : '';
            const blockedLine = run.blocked_reason
                ? `<div class="wf-card-error">受阻：${esc(run.blocked_reason)}</div>` : '';
            const errorLine = run.error
                ? `<div class="wf-card-error">错误：${esc(run.error)}</div>` : '';
            const outputValues = (result && result.outputs && Object.keys(result.outputs).length)
                ? `<div class="wf-card-meta">输出值：${esc(JSON.stringify(result.outputs).slice(0, 300))}</div>`
                : '';
            const artifacts = (result && Array.isArray(result.artifacts) ? result.artifacts : [])
                .filter(Boolean);
            const artifactLine = artifacts.length
                ? `<div class="wf-card-links">产物：${artifacts.map((p) =>
                    `<a class="wf-card-link" href="${fileViewUrl(p)}" target="_blank" rel="noopener" title="${esc(p)}">${esc(String(p).split('/').pop() || p)}</a>`
                ).join(' ')}</div>` : '';
            const evidenceLinks = [];
            const resultPath = run.result_path || (result && result.result_path) || '';
            if (resultPath) {
                evidenceLinks.push(`<a class="wf-card-link" href="${fileViewUrl(resultPath)}" target="_blank" rel="noopener">结果</a>`);
            }
            if (run.log_path) {
                evidenceLinks.push(`<a class="wf-card-link" href="${fileViewUrl(run.log_path)}" target="_blank" rel="noopener">日志</a>`);
            }
            if (run.meta_path) {
                evidenceLinks.push(`<a class="wf-card-link" href="${fileViewUrl(run.meta_path)}" target="_blank" rel="noopener">证据</a>`);
            }
            const evidenceLine = evidenceLinks.length
                ? `<div class="wf-card-links">证据：${evidenceLinks.join(' ')}</div>` : '';
            const outdatedChip = run.outdated
                ? '<span class="wf-chip wf-outdated" title="上游步骤已更新，此步结果已过期">结果已过期</span>' : '';
            const openBtn = (executor !== 'script' && run.session_id)
                ? `<button data-act="open" data-session="${esc(run.session_id)}" title="打开会话">会话</button>` : '';
            const repairBtn = status === 'failed' && canEdit
                ? `<button data-act="repair">修复</button>` : '';
            const editBtns = canEdit
                ? '<button data-act="manual-edit">编辑</button>'
                  + '<button data-act="edit">在对话中修改</button>'
                : '';
            return `<div class="wf-card ${status}" data-index="${index}" data-step="${esc(stepDef.id)}">
                <div class="wf-card-head">
                    <span class="wf-card-drag" draggable="true" title="拖动调整顺序">⠿</span>
                    <span class="wf-card-idx">${index + 1}</span>
                    <span class="wf-card-name" title="${esc(stepDef.name)}">${esc(stepDef.name)}</span>
                    <span class="wf-card-status ${iconClass(status)}">${icon(status)}</span>
                </div>
                ${currentTool}
                ${summaryLine}
                ${blockedLine}
                ${errorLine}
                <div class="wf-card-req">${esc(stepDef.requirement)}</div>
                ${scriptLine}
                ${outputsLine}
                ${outputValues}
                ${timeoutLine}
                ${artifactLine}
                ${evidenceLine}
                <div class="wf-card-foot">
                    <span class="wf-chip wf-exec-chip">${esc(execLabel)}</span>
                    ${sources}${duration}${outdatedChip}
                    <span class="wf-card-actions">
                        ${repairBtn}
                        ${editBtns}
                        ${openBtn}
                    </span>
                </div>
            </div>`;
        }).join('');
        container.querySelectorAll('.wf-card').forEach((card) => {
            const index = Number(card.dataset.index);
            card.addEventListener('click', (event) => {
                if (event.target.closest('a')) return;
                const button = event.target.closest('button[data-act]');
                if (button) {
                    event.stopPropagation();
                    const act = button.dataset.act;
                    if (act === 'manual-edit') openManualEdit(index);
                    else if (act === 'edit') fillComposer(`修改第 ${index + 1} 步：`);
                    else if (act === 'repair') fillComposer(`修复第 ${index + 1} 步：`);
                    else if (act === 'open' && button.dataset.session) openSessionInNewWindow(button.dataset.session);
                    return;
                }
                card.classList.toggle('expanded');
            });

            const handle = card.querySelector('.wf-card-drag');
            if (handle) {
                handle.addEventListener('click', (event) => event.stopPropagation());
                handle.addEventListener('dragstart', (event) => {
                    if (st.status === 'running' || !canEdit) { event.preventDefault(); return; }
                    state.dragIndex = index;
                    card.classList.add('dragging');
                    event.dataTransfer.effectAllowed = 'move';
                    try { event.dataTransfer.setData('text/plain', String(index)); } catch (e) { /* ignore */ }
                });
                handle.addEventListener('dragend', () => {
                    state.dragIndex = -1;
                    container.querySelectorAll('.wf-card').forEach((c) => {
                        c.classList.remove('dragging', 'drag-over-top', 'drag-over-bottom');
                    });
                });
            }
            const clearDragMarks = () => card.classList.remove('drag-over-top', 'drag-over-bottom');
            card.addEventListener('dragover', (event) => {
                if (state.dragIndex < 0 || state.dragIndex === index) return;
                event.preventDefault();
                event.dataTransfer.dropEffect = 'move';
                const rect = card.getBoundingClientRect();
                const after = event.clientY > rect.top + rect.height / 2;
                card.classList.toggle('drag-over-top', !after);
                card.classList.toggle('drag-over-bottom', after);
            });
            card.addEventListener('dragleave', clearDragMarks);
            card.addEventListener('drop', async (event) => {
                if (state.dragIndex < 0 || state.dragIndex === index) return;
                event.preventDefault();
                const rect = card.getBoundingClientRect();
                const after = event.clientY > rect.top + rect.height / 2;
                const dropIndex = index + (after ? 1 : 0);
                const from = state.dragIndex;
                state.dragIndex = -1;
                clearDragMarks();
                await moveStep(from, dropIndex);
            });
        });
    }

    async function moveStep(from, to) {
        if (from === to || from < 0) return;
        const workflow = state.currentWorkflow;
        if (!workflow) return;
        if ((state.currentState || {}).status === 'running') {
            toast('工作流正在运行，无法调整顺序');
            return;
        }
        const steps = workflow.steps.slice();
        const [moved] = steps.splice(from, 1);
        steps.splice(to, 0, moved);
        const pos = new Map(steps.map((s, i) => [s.id, i]));
        for (let i = 0; i < steps.length; i++) {
            for (const src of steps[i].sources) {
                const srcIndex = pos.get(src);
                if (srcIndex === undefined || srcIndex >= i) {
                    const srcName = (steps[srcIndex] || workflow.steps.find(s => s.id === src) || {}).name || src;
                    toast(`不能移动：「${steps[i].name}」依赖「${srcName}」，必须排在其后`);
                    renderCards();
                    return;
                }
            }
        }
        try {
            await apiFetch(`/api/workspaces/${ws()}/workflows/${workflow.id}`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                version: 3,
                name: workflow.name,
                description: workflow.description,
                inputs: workflow.inputs || {},
                steps,
            }),
            });
            await open(workflow.id);
            toast('步骤顺序已更新');
        } catch (error) {
            toast('调整顺序失败：' + (error.message || '未知错误'));
            renderCards();
        }
    }

    async function forkWorkflow(workflowId) {
        try {
            const data = await apiFetch(`/api/workspaces/${ws()}/workflows/${workflowId}/fork`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: '{}',
            });
            const workflow = data.workflow || {};
            toast(`已复制工作流「${workflow.name || '副本'}」`);
            await loadWorkflows();
            if (workflow.id) await openWorkflowById(workflow.id);
        } catch (error) { toast('复制失败：' + error.message); }
    }

    function openResults() {
        const st = state.currentState || {};
        if (!st.results_dir) {
            toast('还没有运行结果');
            return;
        }
        const rel = `${st.results_dir}/summary.md`;
        window.open(fileViewUrl(rel), '_blank', 'noopener,noreferrer');
    }

    function openWorkflowEdit(workflow) {
        if ((state.currentState || {}).status === 'running') {
            toast('工作流正在运行，无法修改');
            return;
        }
        const modal = document.createElement('div');
        modal.className = 'modal';
        modal.innerHTML = `
            <div class="modal-backdrop"></div>
            <div class="modal-content wf-edit-modal">
                <div class="modal-header">
                    <h2>编辑工作流</h2>
                    <button type="button" class="modal-close" aria-label="关闭">×</button>
                </div>
                <div class="modal-body">
                    <label class="wf-edit-field">名称
                        <input type="text" class="wf-wf-name" maxlength="50" value="${esc(workflow.name)}">
                    </label>
                    <label class="wf-edit-field">描述
                        <textarea class="wf-wf-desc" rows="3" maxlength="2000">${esc(workflow.description || '')}</textarea>
                    </label>
                    <label class="wf-edit-field">运行参数（JSON Schema）
                        <div class="wf-edit-hint">type=object，properties 定义字段，required 为必填 key 数组；
                            支持 string（format: textarea/password/secret/date/date-time 或 enum）、array（items.enum 多选）、boolean、integer、number。
                            敏感字段（密码/账号/令牌等）用 format: password 或 secret，不能设 default，值至少 4 字符；真实值只保存在本机运行配置，不进对话记录。</div>
                        <textarea class="wf-wf-inputs-json" rows="12" spellcheck="false">${esc(JSON.stringify(workflow.inputs || { type: 'object', properties: {} }, null, 2))}</textarea>
                    </label>
                </div>
                <div class="modal-footer">
                    <span class="wf-edit-status"></span>
                    <span class="wf-edit-footer-actions">
                        <button type="button" class="btn wf-wf-cancel">取消</button>
                        <button type="button" class="btn btn-primary wf-wf-save">保存</button>
                    </span>
                </div>
            </div>`;
        const close = () => {
            modal.remove();
            document.removeEventListener('keydown', onKey);
        };
        const onKey = (event) => { if (event.key === 'Escape') close(); };
        document.addEventListener('keydown', onKey);
        modal.querySelector('.modal-backdrop').addEventListener('click', close);
        modal.querySelector('.modal-close').addEventListener('click', close);
        modal.querySelector('.wf-wf-cancel').addEventListener('click', close);
        modal.querySelector('.wf-wf-save').addEventListener('click', async () => {
            const status = modal.querySelector('.wf-edit-status');
            const name = modal.querySelector('.wf-wf-name').value.trim();
            if (!name) { status.textContent = '名称不能为空'; return; }
            let inputSchema;
            try {
                inputSchema = JSON.parse(modal.querySelector('.wf-wf-inputs-json').value || '{}');
            } catch (error) {
                status.textContent = '运行参数不是合法 JSON：' + (error.message || '解析失败');
                return;
            }
            const btn = modal.querySelector('.wf-wf-save');
            btn.disabled = true;
            status.textContent = '保存中…';
            try {
                await apiFetch(`/api/workspaces/${ws()}/workflows/${workflow.id}`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        version: 3,
                        name,
                        description: modal.querySelector('.wf-wf-desc').value.trim(),
                        inputs: inputSchema,
                        steps: workflow.steps,
                    }),
                });
                close();
                await open(workflow.id);
                toast('工作流已保存');
            } catch (error) {
                btn.disabled = false;
                status.textContent = '保存失败：' + (error.message || '未知错误');
            }
        });
        document.body.appendChild(modal);
        modal.querySelector('.wf-wf-name').focus();
    }

    function openManualEdit(index) {
        const workflow = state.currentWorkflow;
        const st = state.currentState || {};
        if (!workflow || !workflow.steps[index]) return;
        if (st.status === 'running') {
            toast('工作流正在运行，无法修改');
            return;
        }
        const stepDef = workflow.steps[index];
        const earlier = workflow.steps.slice(0, index);
        const executor = stepDef.executor || 'script';
        const outputs = Array.isArray(stepDef.outputs) ? stepDef.outputs : [];
        const timeout = stepDef.timeout_seconds || 900;
        const scriptPath = stepDef.script_path
            || `.cili/workflows/${workflow.id}/steps/${stepDef.id}/script.py`;
        const modal = document.createElement('div');
        modal.className = 'modal';
        const sourceRows = earlier.length
            ? earlier.map((s, i) => `
                <label class="wf-edit-source-item">
                    <input type="checkbox" value="${esc(s.id)}"${stepDef.sources.includes(s.id) ? ' checked' : ''}>
                    <span>${i + 1}. ${esc(s.name)}</span>
                </label>`).join('')
            : '<div class="wf-edit-hint">这是第一步，没有可选的更早步骤。</div>';
        const scriptHint = executor === 'script'
            ? `<div class="wf-edit-hint">脚本文件：<code>${esc(scriptPath)}</code><br>
                脚本内容不能在面板里直接编辑，请在对话中让 AI 用 <code>workflow.update_script</code> 整文件写入，
                然后调用 <code>workflow.register</code> 重新注册；脚本或本步定义改动后需重新注册才能运行。</div>`
            : '<div class="wf-edit-hint">worker/lite 步骤由独立代理会话执行，需调用 submit_step_result 提交结果。</div>';
        modal.innerHTML = `
            <div class="modal-backdrop"></div>
            <div class="modal-content wf-edit-modal">
                <div class="modal-header">
                    <h2>修改第 ${index + 1} 步</h2>
                    <button type="button" class="modal-close" aria-label="关闭">×</button>
                </div>
                <div class="modal-body">
                    <label class="wf-edit-field">标题
                        <input type="text" class="wf-edit-name" maxlength="60" value="${esc(stepDef.name)}">
                    </label>
                    <label class="wf-edit-field">内容
                        <textarea class="wf-edit-req" rows="7" maxlength="8000">${esc(stepDef.requirement)}</textarea>
                    </label>
                    <div class="wf-edit-row">
                        <label class="wf-edit-field">执行器
                            <select class="wf-edit-executor">
                                <option value="script"${executor === 'script' ? ' selected' : ''}>script（本地脚本）</option>
                                <option value="worker"${executor === 'worker' ? ' selected' : ''}>worker（代理）</option>
                                <option value="lite"${executor === 'lite' ? ' selected' : ''}>lite（轻量代理）</option>
                            </select>
                        </label>
                        <label class="wf-edit-field">超时（秒）
                            <input type="number" class="wf-edit-timeout" min="5" max="14400" step="1" value="${esc(timeout)}">
                        </label>
                    </div>
                    <label class="wf-edit-field">输出键（结果 JSON 顶层键，逗号/空格分隔）
                        <input type="text" class="wf-edit-outputs" value="${esc(outputs.join(', '))}" placeholder="例如：rows, report_path">
                    </label>
                    ${scriptHint}
                    <div class="wf-edit-field">前置选择
                        <div class="wf-edit-hint">可多选；只能选择本步之前的步骤。</div>
                        <div class="wf-edit-sources">${sourceRows}</div>
                    </div>
                </div>
                <div class="modal-footer">
                    <span class="wf-edit-status"></span>
                    <span class="wf-edit-footer-actions">
                        <button type="button" class="btn wf-edit-cancel">取消</button>
                        <button type="button" class="btn btn-primary wf-edit-save">保存</button>
                    </span>
                </div>
            </div>`;
        const close = () => {
            modal.remove();
            document.removeEventListener('keydown', onKey);
        };
        const onKey = (event) => { if (event.key === 'Escape') close(); };
        document.addEventListener('keydown', onKey);
        modal.querySelector('.modal-backdrop').addEventListener('click', close);
        modal.querySelector('.modal-close').addEventListener('click', close);
        modal.querySelector('.wf-edit-cancel').addEventListener('click', close);
        modal.querySelector('.wf-edit-save').addEventListener('click', async () => {
            const name = modal.querySelector('.wf-edit-name').value.trim();
            const requirement = modal.querySelector('.wf-edit-req').value.trim();
            const status = modal.querySelector('.wf-edit-status');
            if (!name || !requirement) {
                status.textContent = '标题和内容不能为空';
                return;
            }
            const newExecutor = modal.querySelector('.wf-edit-executor').value;
            const outputsRaw = modal.querySelector('.wf-edit-outputs').value.trim();
            const newOutputs = outputsRaw
                ? outputsRaw.split(/[\s,，、]+/).map((item) => item.trim()).filter(Boolean)
                : [];
            const timeoutRaw = Number(modal.querySelector('.wf-edit-timeout').value);
            if (!Number.isInteger(timeoutRaw) || timeoutRaw < 5 || timeoutRaw > 14400) {
                status.textContent = '超时必须是 5–14400 之间的整数秒';
                return;
            }
            const sources = Array.from(
                modal.querySelectorAll('.wf-edit-sources input[type="checkbox"]:checked'))
                .map((cb) => cb.value);
            const steps = workflow.steps.map((s, i) => (i === index
                ? {
                    ...s, name, requirement, sources,
                    executor: newExecutor, outputs: newOutputs, timeout_seconds: timeoutRaw,
                }
                : s));
            const btn = modal.querySelector('.wf-edit-save');
            btn.disabled = true;
            status.textContent = '保存中…';
            try {
                await apiFetch(`/api/workspaces/${ws()}/workflows/${workflow.id}`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                    version: 3,
                    name: workflow.name,
                    description: workflow.description,
                    inputs: workflow.inputs || {},
                    steps,
                }),
                });
                close();
                await open(workflow.id);
                toast('步骤已保存');
            } catch (error) {
                btn.disabled = false;
                status.textContent = '保存失败：' + (error.message || '未知错误');
            }
        });
        document.body.appendChild(modal);
        modal.querySelector('.wf-edit-name').focus();
    }

    function fillComposer(text) {
        try {
            if (!chatInput) return;
            chatInput.value = text;
            chatInput.focus();
            chatInput.dispatchEvent(new Event('input'));
        } catch (e) { /* ignore */ }
    }

    // ── 轮询 / 回合结束 ────────────────────────────────────

    function startPolling() {
        if (state.polling) return;
        state.polling = setInterval(tick, 2000);
    }

    function stopPolling() {
        if (!state.polling) return;
        clearInterval(state.polling);
        state.polling = null;
    }

    async function refreshCurrent() {
        if (!state.currentWorkflowId) return;
        try {
            const data = await apiFetch(`/api/workspaces/${ws()}/workflows/${state.currentWorkflowId}`);
            state.currentWorkflow = data.workflow;
            state.currentState = data.state;
            renderPanel();
            if (data.is_running || state.currentState?.status === 'running') startPolling();
        } catch (e) { /* 下一轮重试 */ }
    }

    async function tick() {
        if (!state.workspaceUuid) { stopPolling(); return; }
        try {
            await loadWorkflowsQuiet();
            await refreshCurrent();
        } catch (error) { /* 下一轮重试 */ }
        const running = state.workflows.some((item) => workflowStatus(item) === 'running')
            || state.currentState?.status === 'running';
        if (!running) stopPolling();
    }

    async function refresh() {
        await loadWorkflows();
        await refreshCurrent();
    }

    async function loadWorkflowsQuiet() {
        try {
            const data = await apiFetch(`/api/workspaces/${ws()}/workflows`);
            state.workflows = data.workflows || [];
            renderSidebar();
        } catch (e) { /* ignore */ }
    }

    async function onTurnComplete(sessionId) {
        if (!sessionId) return;
        if (!state.currentWorkflowId) {
            // 旧版未绑定会话：历史数据里若曾绑定工作流，补开并选中
            try {
                const data = await apiFetch(`/api/workspaces/${ws()}/workflows/panel-sessions/by-session/${encodeURIComponent(sessionId)}`);
                if (data.workflow_id) {
                    await open(data.workflow_id);
                    await loadWorkflows();
                }
            } catch (e) { /* ignore */ }
            return;
        }
        try {
            await refreshCurrent();
            loadWorkflowsQuiet();
        } catch (e) { /* ignore */ }
    }

    // ── 跨会话事件（sse-client 转发） ──────────────────────

    function onBusEvent(event) {
        if (!event || !state.workspaceUuid) return;
        if (event.type === 'workflow_run_announcement') {
            // 运行开始时后端往对话里插了一条 user 消息：重拉会话显示它
            if (currentSession && event.session_id === currentSession.session_id) {
                loadSession(currentSession.session_id);
            }
            return;
        }
        if (event.type === 'workflow_changed' && event.action === 'run_finished') {
            resumePanelQueue(event.workflow_id);
        }
        if (event.type === 'workflow_changed' && event.action === 'deleted') {
            const deletedId = String(event.workflow_id || '');
            if (state.currentWorkflowId === deletedId) close();
            const panel = currentSession && currentSession.metadata && currentSession.metadata.workflow_panel;
            if (panel && String(panel.workflow_id || '') === deletedId) {
                currentSession.metadata.workflow_panel = { workflow_id: '' };
                if (typeof updateComposerButtons === 'function') updateComposerButtons();
            }
        }
    }

    async function resumePanelQueue(workflowId) {
        // 运行期间用户发的消息被排队；工作流结束后会话空闲，主动唤醒后台泵
        const panel = currentSession && currentSession.metadata && currentSession.metadata.workflow_panel;
        if (!panel || String(panel.workflow_id || '') !== String(workflowId || '')) return;
        const sid = currentSession.session_id;
        try {
            const data = await apiFetch(`/api/workspaces/${ws()}/sessions/${encodeURIComponent(sid)}/queue`);
            if (!currentSession || currentSession.session_id !== sid) return;
            if (!(data.items || []).length) return;
            await apiFetch(`/api/workspaces/${ws()}/sessions/${encodeURIComponent(sid)}/queue/resume`, {
                method: 'POST',
            });
        } catch (error) { /* 用户下一次发送时也会尝试投递 */ }
    }

    window.WorkflowPane = {
        init,
        reset,
        open,
        openNew,
        openForSession,
        openWorkflowById,
        openSessionInNewWindow,
        newWorkflow: newWorkflow,
        forkWorkflow,
        onBusEvent,
        startRun: () => startRunFor(state.currentWorkflowId),
        close,
        refresh,
        getSidebarEntries,
        getCurrentWorkflowId: () => state.currentWorkflowId,
        getCurrentWorkflow: () => state.currentWorkflow,
        getCurrentState: () => state.currentState,
        setHidden,
        importFile: importWorkflowFile,
        exportWorkflow,
        removeWorkflow: deleteWorkflow,
        onTurnComplete,
        // 运行表单字段渲染/读取（对话内工作流表单卡复用）
        inputFields,
        renderRunField,
        readRunField,
        runFieldValue,
        collectRunForm,
    };
})();
