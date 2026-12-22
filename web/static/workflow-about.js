/* 「关于工作流」：工作流定义、步骤与最近运行信息（ID 可复制） */
(function () {
    'use strict';

    const state = {
        workflowId: '',
        workspaceUuid: '',
        requestSeq: 0,
        bound: false,
    };

    function esc(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, (c) => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
        }[c]));
    }

    function copyBtn(value, label) {
        if (!value) return '';
        return `<button type="button" class="btn btn-small wf-about-copy" data-copy="${esc(value)}">${esc(label || '复制')}</button>`;
    }

    function gridRow(label, html) {
        return `<div class="wf-about-k">${esc(label)}</div><div class="wf-about-v">${html}</div>`;
    }

    function formatDuration(ms) {
        const n = Number(ms || 0);
        if (!Number.isFinite(n) || n <= 0) return '';
        if (n < 1000) return n + ' ms';
        const totalSec = n / 1000;
        if (totalSec < 60) return totalSec.toFixed(1).replace(/\.0$/, '') + ' 秒';
        const mins = Math.floor(totalSec / 60);
        const secs = Math.round(totalSec % 60);
        if (mins < 60) return mins + ' 分 ' + secs + ' 秒';
        return Math.floor(mins / 60) + ' 小时 ' + (mins % 60) + ' 分';
    }

    function workflowStatusText(st) {
        const status = st.status || 'idle';
        const outcome = st.outcome || '';
        if (status === 'completed') {
            if (outcome === 'blocked') return '受阻';
            if (outcome === 'partial') return '部分完成';
            if (outcome === 'failed') return '失败';
            if (outcome === 'stopped') return '已停止';
            return '已完成';
        }
        return {
            idle: '未运行', running: '运行中', failed: '失败',
            stopped: '已停止', interrupted: '已中断',
        }[status] || status;
    }

    function workflowStatusClass(st) {
        const status = st.status || 'idle';
        if (status === 'completed') {
            if (st.outcome === 'blocked' || st.outcome === 'partial') return 'interrupted';
            if (st.outcome === 'failed') return 'failed';
            return 'ok';
        }
        if (status === 'failed') return 'failed';
        if (status === 'running') return 'running';
        if (status === 'interrupted') return 'interrupted';
        return '';
    }

    function stepStatusLabel(status, outdated) {
        const label = {
            pending: '等待', running: '运行中', done: '完成', blocked: '受阻',
            failed: '失败', stopped: '已停止', interrupted: '已中断',
        }[status] || status || '等待';
        return outdated ? label + ' · 已过期' : label;
    }

    function executorLabel(executor) {
        return { script: '脚本', worker: 'worker', lite: 'lite' }[executor] || executor || '—';
    }

    function scriptStatusLabel(status) {
        return {
            ok: '已注册', stale: '已失效', unverified: '哈希失配', unregistered: '未注册',
        }[status] || status;
    }

    function ownerLabel(owner) {
        const data = owner || {};
        const label = data.owner_user_label || data.owner_node_name
            || data.owner_user_id || data.owner_node_id;
        if (!label) return '未归属';
        return label + (data.owner_mine === false ? '（他人）' : '');
    }

    function renderInputs(fields, savedKeys) {
        if (!fields.length) return '<span class="wf-about-muted">（无）</span>';
        const chips = fields.map((field) => {
            const extras = [field.kind || 'text'];
            if (field.required) extras.push('必填');
            if (field.secret) extras.push('敏感');
            return `<span class="wf-about-chip">${esc(field.label || field.key)} `
                + `<code>${esc(field.key)}</code> · ${esc(extras.join(' / '))}</span>`;
        }).join('');
        const saved = savedKeys && savedKeys.length
            ? `<div class="wf-about-muted wf-about-saved">已保存敏感输入：${esc(savedKeys.join('、'))}</div>`
            : '';
        return `<div class="wf-about-chips">${chips}</div>${saved}`;
    }

    function renderSteps(steps, items) {
        if (!steps.length) {
            return '<div class="wf-about-muted">空草稿，还没有步骤</div>';
        }
        const rows = steps.map((step, index) => {
            const item = items[step.id] || {};
            const tags = [`<span class="wf-about-tag">${esc(executorLabel(step.executor))}</span>`];
            if (step.executor === 'script' && step.stats && step.stats.status) {
                tags.push(`<span class="wf-about-tag">脚本${esc(scriptStatusLabel(step.stats.status))}</span>`);
            }
            return `<div class="wf-about-step">
                <div class="wf-about-step-head">
                    <span class="wf-about-step-idx">${index + 1}</span>
                    <span class="wf-about-step-name">${esc(step.name || '未命名步骤')}</span>
                    ${tags.join('')}
                    <span class="wf-about-step-state">${esc(stepStatusLabel(item.status, !!item.outdated))}</span>
                </div>
                <div class="wf-about-step-meta">
                    <code>${esc(step.id || '')}</code>
                    ${step.outputs && step.outputs.length
                        ? `<span>输出：${esc(step.outputs.join('、'))}</span>` : ''}
                </div>
            </div>`;
        }).join('');
        return `<div class="wf-about-steps">${rows}</div>`;
    }

    function render(data) {
        const workflow = data.workflow || {};
        const st = data.state || {};
        const items = st.items || {};
        const steps = workflow.steps || [];
        const inputFields = data.input_fields || [];
        const savedKeys = data.saved_secret_keys || [];
        const staticErrors = data.static_errors || [];
        const owner = workflow.owner || {};
        const ws = (typeof currentWorkspace !== 'undefined' && currentWorkspace) || null;
        const workspaceName = (ws && (ws.name || ws.workspace_name)) || state.workspaceUuid;
        const status = workflowStatusText(st);
        const statusClass = workflowStatusClass(st);

        const execCounts = { script: 0, worker: 0, lite: 0 };
        steps.forEach((step) => {
            if (step.executor in execCounts) execCounts[step.executor] += 1;
        });
        const stepSummary = steps.length
            ? `步骤 ${steps.length} 个（脚本 ${execCounts.script} / worker ${execCounts.worker} / lite ${execCounts.lite}）`
            : '步骤 0 个';
        const metaLine = [
            workspaceName ? '工作区：' + workspaceName : '',
            '创建者：' + ownerLabel(owner),
            workflow.created_at ? '创建：' + workflow.created_at : '',
            workflow.updated_at ? '更新：' + workflow.updated_at : '',
        ].filter(Boolean).join(' · ');
        const summaryLine = [
            stepSummary,
            `输入项 ${inputFields.length} 个`,
            `最近运行：${status}`,
        ].join(' · ');

        const nodeName = owner.owner_node_name || owner.owner_node_id || '';
        const nodeId = owner.owner_node_id && owner.owner_node_id !== nodeName ? owner.owner_node_id : '';
        const ownerNodeHtml = nodeName
            ? `${esc(nodeName)}${nodeId ? ` <code>${esc(nodeId)}</code>` : ''}`
            : '<span class="wf-about-muted">（未记录）</span>';
        const staticHtml = staticErrors.length
            ? `<ul class="wf-about-errors">${staticErrors.map((msg) => `<li>${esc(msg)}</li>`).join('')}</ul>`
            : '<span class="wf-about-ok">通过</span>';

        const runRows = [
            gridRow('状态', `<span class="wf-badge ${statusClass}">${esc(status)}</span>`
                + ` <span class="wf-about-muted"><code>${esc(st.status || 'idle')}`
                + `${st.outcome ? ' / ' + esc(st.outcome) : ''}</code></span>`),
            gridRow('运行 ID', st.workflow_run_id
                ? `<code>${esc(st.workflow_run_id)}</code> ${copyBtn(st.workflow_run_id)}` : '—'),
            gridRow('开始时间', st.started_at ? esc(st.started_at) : '—'),
            gridRow('结束时间', st.finished_at ? esc(st.finished_at) : '—'),
            gridRow('耗时', formatDuration(st.duration_ms) ? esc(formatDuration(st.duration_ms)) : '—'),
            gridRow('结果目录', st.results_dir
                ? `<code>${esc(st.results_dir)}</code> ${copyBtn(st.results_dir)}` : '—'),
            gridRow('面板会话', st.panel_session_id
                ? `<code>${esc(st.panel_session_id)}</code> ${copyBtn(st.panel_session_id)}` : '—'),
        ];
        if (st.origin_session_id && st.origin_session_id !== st.panel_session_id) {
            runRows.push(gridRow('发起会话',
                `<code>${esc(st.origin_session_id)}</code> ${copyBtn(st.origin_session_id)}`));
        }

        const body = document.getElementById('wf-about-body');
        body.innerHTML = `
            <div class="about-head">
                <div class="about-title-row">
                    <span class="about-name">${esc(workflow.name || '未命名工作流')}</span>
                    ${workflow.hidden ? '<span class="about-badge">已隐藏</span>' : ''}
                    <span class="wf-badge ${statusClass}">${esc(status)}</span>
                    <code>${esc(workflow.id || state.workflowId)}</code>
                    ${copyBtn(workflow.id || state.workflowId, '复制 ID')}
                </div>
                <div class="about-meta">${esc(metaLine)}</div>
                <div class="about-meta">${esc(summaryLine)}</div>
            </div>

            <section class="wf-about-section">
                <h3>定义</h3>
                <div class="wf-about-grid">
                    ${gridRow('描述', workflow.description
                        ? esc(workflow.description) : '<span class="wf-about-muted">（无）</span>')}
                    ${gridRow('定义版本', `v${esc(workflow.version || 3)}`)}
                    ${gridRow('归属节点', ownerNodeHtml)}
                    ${gridRow('输入项', renderInputs(inputFields, savedKeys))}
                    ${gridRow('静态检查', staticHtml)}
                </div>
            </section>

            <section class="wf-about-section">
                <h3>步骤（${steps.length}）</h3>
                ${renderSteps(steps, items)}
            </section>

            <section class="wf-about-section">
                <h3>最近运行</h3>
                <div class="wf-about-grid">
                    ${runRows.join('')}
                </div>
            </section>
        `;
    }

    async function load(seq) {
        const body = document.getElementById('wf-about-body');
        try {
            const response = await fetch(
                `/api/workspaces/${encodeURIComponent(state.workspaceUuid)}/workflows/${encodeURIComponent(state.workflowId)}`,
                { cache: 'no-store' },
            );
            const data = await response.json().catch(() => ({}));
            if (seq !== state.requestSeq) return;
            if (!response.ok) {
                const detail = data && data.detail;
                const message = typeof detail === 'string'
                    ? detail : ((detail && detail.message) || ('HTTP ' + response.status));
                throw new Error(message);
            }
            render(data);
        } catch (error) {
            if (seq !== state.requestSeq) return;
            body.innerHTML = `<div class="about-empty">加载失败：${esc(error.message || '未知错误')}</div>`;
        }
    }

    function copyText(button) {
        const text = button.getAttribute('data-copy') || '';
        if (!text) return;
        const done = () => {
            const old = button.textContent;
            button.textContent = '已复制';
            setTimeout(() => { button.textContent = old; }, 1200);
        };
        const fallback = () => {
            const area = document.createElement('textarea');
            area.value = text;
            area.style.position = 'fixed';
            area.style.opacity = '0';
            document.body.appendChild(area);
            area.select();
            try { document.execCommand('copy'); done(); } catch (e) { /* ignore */ }
            area.remove();
        };
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(done).catch(fallback);
        } else {
            fallback();
        }
    }

    function bind() {
        if (state.bound) return;
        state.bound = true;
        document.getElementById('wf-about-body').addEventListener('click', (event) => {
            const btn = event.target.closest('[data-copy]');
            if (btn) copyText(btn);
        });
    }

    window.WorkflowAbout = {
        open(workflowId) {
            if (!workflowId || typeof currentWorkspace === 'undefined' || !currentWorkspace) return;
            bind();
            state.workflowId = String(workflowId);
            state.workspaceUuid = currentWorkspace.uuid;
            const seq = ++state.requestSeq;
            const body = document.getElementById('wf-about-body');
            body.innerHTML = '<div class="about-loading">加载中…</div>';
            document.getElementById('workflow-about-modal').style.display = 'flex';
            load(seq);
        },
    };
})();