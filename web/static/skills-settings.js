// ── 工作区技能管理（技能在 {workspace}/.cili/skills/，安装即生效、删除即移除）──
// 依赖 utils.js 的 escapeHtml/showToast。
(function () {
    let loadedUuid = '';
    let previewToken = '';
    let candidates = [];
    let busy = false;
    let bound = false;

    function el(id) {
        return document.getElementById(id);
    }

    function setStatus(id, text, isError) {
        const node = el(id);
        if (!node) return;
        node.textContent = text || '';
        node.style.color = isError ? 'var(--ms-danger)' : '';
    }

    async function api(url, options) {
        const response = await fetch(url, options || {});
        let data = null;
        try {
            data = await response.json();
        } catch (e) {
            data = null;
        }
        if (!response.ok) {
            const detail = data && data.detail;
            const message = typeof detail === 'string'
                ? detail
                : (detail && detail.message) || ('HTTP ' + response.status);
            const error = new Error(message);
            error.status = response.status;
            error.code = detail && detail.code;
            throw error;
        }
        return data;
    }

    function formatBytes(n) {
        if (!n) return '0 B';
        if (n < 1024) return n + ' B';
        if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
        return (n / 1024 / 1024).toFixed(1) + ' MB';
    }

    function rolesText(roles) {
        return (roles && roles.length) ? roles.join(' / ') : '全部角色';
    }

    // ── 列表 ─────────────────────────────────────────────────────

    async function load(uuid) {
        loadedUuid = uuid || '';
        const workspaceList = el('skill-workspace-list');
        const builtinList = el('skill-builtin-list');
        if (!workspaceList || !builtinList) return;
        if (!loadedUuid) {
            workspaceList.innerHTML = '';
            builtinList.innerHTML = '';
            return;
        }
        try {
            const data = await api('/api/skills?workspace=' + encodeURIComponent(uuid));
            if (loadedUuid !== uuid) return;
            render(data.skills || []);
            const all = data.skills || [];
            const workspaceCount = all.filter(s => s.source === 'workspace').length;
            setStatus('skill-status',
                `工作区 ${workspaceCount} 个技能，内置 ${all.length - workspaceCount} 个`);
        } catch (e) {
            workspaceList.innerHTML = '';
            builtinList.innerHTML = '';
            setStatus('skill-status', '✗ 加载失败: ' + e.message, true);
        }
    }

    function render(skills) {
        const workspaceSkills = skills.filter(s => s.source === 'workspace');
        const builtinSkills = skills.filter(s => s.source !== 'workspace');
        const workspaceList = el('skill-workspace-list');
        const builtinList = el('skill-builtin-list');

        workspaceList.innerHTML = workspaceSkills.length
            ? section('工作区技能', workspaceSkills, true)
            : '<div class="settings-empty" style="margin: 4px 0 14px;">当前工作区还没有安装技能。点击「添加技能」输入地址安装。</div>';
        builtinList.innerHTML = builtinSkills.length
            ? section('内置技能', builtinSkills, false)
            : '';
    }

    function section(title, skills, deletable) {
        return `<div class="settings-card-head" style="margin: 18px 0 10px;">
            <span class="title">${escapeHtml(title)}</span>
            <span class="sub">${skills.length} 个</span>
        </div>` + skills.map(s => card(s, deletable)).join('');
    }

    function card(skill, deletable) {
        const id = escapeHtml(skill.id);
        const name = escapeHtml(skill.name || skill.id);
        const desc = escapeHtml(skill.description || '');
        const sourceLabel = deletable ? '工作区' : '内置';
        return `<div class="settings-card skill-card">
            <div class="settings-card-head">
                <span class="title">${name}</span>
                <span class="sub"><code>${id}</code></span>
                <span class="spacer"></span>
                <span class="chip ${deletable ? 'chip-ask' : ''}">${sourceLabel}</span>
            </div>
            <div class="skill-desc">${desc}</div>
            <div class="hint" style="margin-top: 6px;">角色：${escapeHtml(rolesText(skill.roles))}</div>
            <div class="settings-actions">
                <button class="btn-secondary skill-view-btn" data-id="${id}" type="button">查看</button>
                ${deletable ? `<button class="btn-secondary skill-delete-btn" data-id="${id}" type="button">删除</button>` : ''}
            </div>
        </div>`;
    }

    async function showDetail(skillId) {
        const detail = el('skill-detail');
        try {
            const data = await api(
                `/api/skills/${encodeURIComponent(skillId)}?workspace=${encodeURIComponent(loadedUuid)}`
            );
            const files = (data.files || []).map(f => escapeHtml(f)).join('、') || '（无子文件）';
            detail.innerHTML = `<div class="settings-card">
                <div class="settings-card-head">
                    <span class="title">${escapeHtml(data.name || data.id)}</span>
                    <span class="sub"><code>${escapeHtml(data.id)}</code> · ${escapeHtml(data.source)}</span>
                    <span class="spacer"></span>
                    <button class="btn-secondary" id="skill-detail-close" type="button">关闭</button>
                </div>
                <div class="skill-desc">${escapeHtml(data.description || '')}</div>
                <div class="hint" style="margin: 6px 0;">角色：${escapeHtml(rolesText(data.roles))} · 文件：${files}</div>
                <pre style="white-space: pre-wrap; max-height: 420px; overflow: auto; padding: 12px; border-radius: 8px; background: var(--ms-inset-bg); font-size: 12px; line-height: 1.55;">${escapeHtml(data.content)}</pre>
            </div>`;
            el('skill-detail-close')?.addEventListener('click', () => {
                detail.innerHTML = '';
            });
            detail.scrollIntoView({ block: 'nearest' });
        } catch (e) {
            setStatus('skill-status', '✗ 读取技能失败: ' + e.message, true);
        }
    }

    async function deleteSkill(skillId) {
        if (busy) return;
        if (!confirm(`删除技能 ${skillId}？删除后立即从工作区移除。`)) return;
        setBusy(true);
        try {
            await api(
                `/api/skills/${encodeURIComponent(skillId)}?workspace=${encodeURIComponent(loadedUuid)}`,
                { method: 'DELETE' }
            );
            showToast('技能已删除：' + skillId);
            el('skill-detail').innerHTML = '';
            await load(loadedUuid);
        } catch (e) {
            setStatus('skill-status', '✗ 删除失败: ' + e.message, true);
        } finally {
            setBusy(false);
        }
    }

    // ── 添加 ─────────────────────────────────────────────────────

    function openInstall() {
        el('skill-install-card').hidden = false;
        resetPreview();
        el('skill-address').focus();
    }

    function closeInstall() {
        el('skill-install-card').hidden = true;
        resetPreview();
    }

    function resetPreview() {
        previewToken = '';
        candidates = [];
        el('skill-address').value = '';
        setStatus('skill-preview-status', '');
        el('skill-candidates').innerHTML = '';
    }

    async function doPreview() {
        const address = el('skill-address').value.trim();
        if (!address) {
            setStatus('skill-preview-status', '请输入技能地址', true);
            return;
        }
        if (busy) return;
        setBusy(true);
        setStatus('skill-preview-status', '正在下载并解析…');
        el('skill-candidates').innerHTML = '';
        try {
            const data = await api('/api/skills/preview', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ workspace: loadedUuid, address: address }),
            });
            previewToken = data.token;
            candidates = data.candidates || [];
            renderCandidates();
            setStatus('skill-preview-status', `解析完成：${candidates.length} 个候选`);
        } catch (e) {
            previewToken = '';
            candidates = [];
            el('skill-candidates').innerHTML = '';
            setStatus('skill-preview-status', '✗ ' + e.message, true);
        } finally {
            setBusy(false);
        }
    }

    function renderCandidates() {
        const wrap = el('skill-candidates');
        if (!candidates.length) {
            wrap.innerHTML = '<div class="settings-empty">地址中没有可安装的技能。</div>';
            return;
        }
        const defaultIndex = candidates.findIndex(c => c.valid);
        const cards = candidates.map((c, index) => {
            const checked = index === defaultIndex ? 'checked' : '';
            const idText = c.id_valid ? c.id : (c.suggested_id || '需要手动填写');
            const warnings = [];
            if ((c.warnings || []).includes('exists')) {
                warnings.push('工作区已有同名技能，请先删除旧技能');
            }
            if ((c.warnings || []).includes('shadows_builtin')) {
                warnings.push('与内置技能同名，安装后将覆盖内置技能');
            }
            return `<div class="settings-card">
                <label style="display: flex; gap: 10px; align-items: flex-start; cursor: pointer;">
                    <input type="radio" name="skill-candidate" value="${index}" ${checked}>
                    <span style="flex: 1;">
                        <span class="title" style="font-weight: 600;">${escapeHtml(c.name || '未命名技能')}</span>
                        <span class="sub"><code>${escapeHtml(idText)}</code></span>
                        <div class="skill-desc">${escapeHtml(c.description || '')}</div>
                        <div class="hint">${c.files} 个文件 · ${formatBytes(c.bytes)} · 角色：${escapeHtml(rolesText(c.roles))}</div>
                        ${c.path ? `<div class="hint">子目录：<code>${escapeHtml(c.path)}</code></div>` : ''}
                        ${c.error ? `<div class="hint" style="color: var(--ms-danger);">${escapeHtml(c.error)}</div>` : ''}
                        ${warnings.length ? `<div class="hint" style="color: var(--ms-danger);">${warnings.join('；')}</div>` : ''}
                    </span>
                </label>
            </div>`;
        }).join('');

        wrap.innerHTML = cards + `<div class="settings-card">
            <div class="setting-row">
                <label for="skill-install-id">技能 id</label>
                <div class="control">
                    <input type="text" id="skill-install-id" placeholder="留空使用候选 id">
                    <div class="hint">小写字母/数字/中划线，可留空；候选 id 不合法时必须填写</div>
                </div>
            </div>
            <div class="settings-actions">
                <button class="btn-primary" id="skill-install-confirm" type="button">安装选中技能</button>
                <span id="skill-install-status" class="hint"></span>
            </div>
        </div>`;
        el('skill-install-confirm')?.addEventListener('click', doInstall);
    }

    async function doInstall() {
        if (busy) return;
        const checked = document.querySelector('input[name="skill-candidate"]:checked');
        if (!checked) {
            setStatus('skill-install-status', '请选择一个候选技能', true);
            return;
        }
        const candidate = candidates[Number(checked.value)];
        if (!candidate) return;
        if ((candidate.warnings || []).includes('exists')) {
            setStatus('skill-install-status', '工作区已有同名技能，请先删除旧技能', true);
            return;
        }

        const idInput = el('skill-install-id');
        const payload = {
            workspace: loadedUuid,
            token: previewToken,
            select: candidate.path || '',
            id: idInput && idInput.value.trim() ? idInput.value.trim() : null,
            overwrite: false,
        };

        if ((candidate.warnings || []).includes('shadows_builtin')) {
            const ok = confirm(`技能 ${candidate.id} 与内置技能同名，安装后将覆盖内置技能。继续？`);
            if (!ok) return;
            payload.overwrite = true;
        }

        setBusy(true);
        try {
            let result;
            try {
                result = await api('/api/skills/install', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload),
                });
            } catch (e) {
                if (e.status === 409 && e.code === 'shadows_builtin' && !payload.overwrite) {
                    if (!confirm(`技能 ${candidate.id} 与内置技能同名，安装后将覆盖内置技能。继续？`)) {
                        setStatus('skill-install-status', '已取消安装', true);
                        return;
                    }
                    payload.overwrite = true;
                    result = await api('/api/skills/install', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(payload),
                    });
                } else {
                    throw e;
                }
            }
            showToast('技能已安装：' + result.id);
            closeInstall();
            await load(loadedUuid);
        } catch (e) {
            setStatus('skill-install-status', '✗ ' + e.message, true);
        } finally {
            setBusy(false);
        }
    }

    // ── AI 创建 ──────────────────────────────────────────────────

    function aiCreate() {
        const modal = el('workspace-settings-modal');
        if (modal) modal.style.display = 'none';
        el('new-session-btn')?.click();
        setTimeout(() => {
            const input = el('chat-input');
            if (!input) return;
            input.value = '请使用 skill-creator 在当前工作区创建一个技能：';
            input.focus();
        }, 120);
    }

    // ── 事件绑定 ─────────────────────────────────────────────────

    function setBusy(value) {
        busy = value;
        ['skill-preview-btn', 'skill-install-btn', 'skill-refresh-btn'].forEach(id => {
            const node = el(id);
            if (node) node.disabled = value;
        });
        const confirmBtn = el('skill-install-confirm');
        if (confirmBtn) confirmBtn.disabled = value;
        document.querySelectorAll('.skill-delete-btn').forEach(btn => {
            btn.disabled = value;
        });
    }

    function onListClick(event) {
        const viewBtn = event.target.closest('.skill-view-btn');
        if (viewBtn) {
            showDetail(viewBtn.dataset.id);
            return;
        }
        const deleteBtn = event.target.closest('.skill-delete-btn');
        if (deleteBtn) {
            deleteSkill(deleteBtn.dataset.id);
        }
    }

    function bindEvents() {
        if (bound) return;
        bound = true;
        el('skill-refresh-btn')?.addEventListener('click', () => load(loadedUuid));
        el('skill-install-btn')?.addEventListener('click', openInstall);
        el('skill-cancel-btn')?.addEventListener('click', closeInstall);
        el('skill-preview-btn')?.addEventListener('click', doPreview);
        el('skill-address')?.addEventListener('keydown', event => {
            if (event.key === 'Enter') {
                event.preventDefault();
                doPreview();
            }
        });
        el('skill-ai-create-btn')?.addEventListener('click', aiCreate);
        el('skill-workspace-list')?.addEventListener('click', onListClick);
        el('skill-builtin-list')?.addEventListener('click', onListClick);
    }

    function openSkillsModal() {
        if (typeof currentWorkspace === 'undefined' || !currentWorkspace) {
            if (typeof showToast === 'function') showToast('请先选择工作区');
            return;
        }
        el('skills-modal').style.display = 'flex';
        window.SkillSettings.init(currentWorkspace.uuid);
    }

    document.addEventListener('DOMContentLoaded', () => {
        el('skills-btn')?.addEventListener('click', openSkillsModal);
    });

    window.SkillSettings = {
        init(uuid) {
            bindEvents();
            closeInstall();
            el('skill-detail').innerHTML = '';
            load(uuid);
        },
    };
})();
