// ── 会话/工作流侧栏列表与批量操作 ──
// 依赖 app.js: currentWorkspace, currentSession, showToast, setCurrentSession, chat 渲染等全局。

let sessionOwnerScope = 'all';  // all | mine | others

async function loadSessions() {
    if (!currentWorkspace) return;

    try {
        const response = await fetch(
            `/api/workspaces/${currentWorkspace.uuid}/sessions?scope=${sessionOwnerScope}`
        );
        const data = await response.json();
        sessions = data.sessions;
        // 列表自带运行态：首屏直接标出正在跑的会话，后续由 SSE 推送更新
        syncSessionActivityFromSessions();
        renderSidebarList();
    } catch (error) {
        console.error('Failed to load sessions:', error);
        sessionsList.innerHTML = '<div class="empty-state">加载会话失败</div>';
    }
}

// ── 会话运行态标记（侧栏头像右下角脉冲点） ─────────────────
// running=true：master 回合在跑（主色）；background>0：仅有后台 agent/shell（琥珀色）。
// 只切已有行的 class，不重绘整表，避免轮询让列表闪动。
let sessionActivity = {};            // session_id -> {running, background}

function syncSessionActivityFromSessions() {
    sessionActivity = {};
    for (const s of sessions) {
        if (s.running || s.background) {
            sessionActivity[s.session_id] = {
                running: !!s.running,
                background: s.background || 0,
            };
        }
    }
}

function applySessionActivity() {
    if (!sessionsList) return;
    sessionsList.querySelectorAll('.session-item[data-session-id]').forEach(row => {
        const badge = row.querySelector('.session-owner-badge');
        if (!badge) return;
        const live = sessionActivity[row.dataset.sessionId];
        const running = !!(live && live.running);
        const background = live ? (live.background || 0) : 0;
        badge.classList.toggle('busy', running);
        badge.classList.toggle('busy-bg', !running && background > 0);
        const base = badge.dataset.ownerTitle || '';
        const state = running
            ? ' · 正在运行'
            : (background > 0 ? ` · ${background} 个后台任务运行中` : '');
        badge.title = base + state;
    });
}

async function refreshSessionActivity() {
    if (!currentWorkspace) return;
    const wsId = currentWorkspace.uuid;
    try {
        const resp = await fetch(`/api/workspaces/${wsId}/sessions/activity`);
        if (!resp.ok) return;
        const data = await resp.json();
        // 请求期间已切走工作区：旧数据不得写进新列表
        if (!currentWorkspace || currentWorkspace.uuid !== wsId) return;
        sessionActivity = data.activity || {};
        applySessionActivity();
    } catch (e) { /* 失败沿用上次标记，不打扰用户 */ }
}

// 服务端 SSE 推送的活动快照（session_activity 事件）
function applySessionActivitySnapshot(activity) {
    sessionActivity = activity || {};
    applySessionActivity();
}

// ── 会话与工作流合并列表 ───────────────────────────────────

function sessionSidebarEntry(session) {
    return {
        type: 'session',
        id: session.session_id,
        name: session.display_name || session.name || session.preview || '未命名',
        hidden: !!session.hidden,
        updated_at: session.updated_at || '',
        session,
    };
}

function workflowSidebarEntry(item) {
    return {
        type: 'workflow',
        id: item.id,
        name: item.name || '未命名工作流',
        hidden: !!item.hidden,
        status: item.status || 'idle',
        progress: item.progress || '',
        updated_at: item.updated_at || '',
        owner_mine: item.owner_mine,
        owner_label: item.owner_label || '',
    };
}

// 当前类型下的侧栏条目，按 updated_at 倒序（工作流数据由 WorkflowPane 提供）
function collectSidebarEntries() {
    let entries;
    if (sidebarFilter === 'workflow') {
        entries = [];
        if (window.WorkflowPane && typeof WorkflowPane.getSidebarEntries === 'function') {
            for (const item of WorkflowPane.getSidebarEntries()) {
                if (!!item.hidden !== showHiddenSessions) continue;
                entries.push(workflowSidebarEntry(item));
            }
        }
    } else {
        entries = sessions
            .filter(session => !!session.hidden === showHiddenSessions)
            .map(sessionSidebarEntry);
    }
    entries.sort((a, b) => {
        if (a.updated_at !== b.updated_at) return a.updated_at < b.updated_at ? 1 : -1;
        return a.id < b.id ? 1 : -1;
    });
    return entries;
}

function emptySidebarText() {
    if (showHiddenSessions) return '没有隐藏项';
    return sidebarFilter === 'workflow' ? '暂无工作流' : '暂无会话';
}

let _sidebarRenderSig = '';

function renderSidebarList() {
    // 未选工作区时保留调用方写入的空状态文案
    if (!currentWorkspace || !sessionsList) return;
    const entries = collectSidebarEntries();

    // 工作流运行中每 2s 轮询都会触发重绘：内容没变就跳过，避免整列表闪动
    const currentWorkflowId = (window.WorkflowPane
        && typeof WorkflowPane.getCurrentWorkflowId === 'function')
        ? WorkflowPane.getCurrentWorkflowId() : '';
    const sig = [
        isMultiSelectMode ? '1' : '0',
        showHiddenSessions ? '1' : '0',
        sidebarFilter,
        currentSession ? currentSession.session_id : '',
        currentWorkflowId,
        entries.map(e => `${e.type}:${e.id}:${e.name}:${e.hidden ? 1 : 0}:${e.status || ''}:${e.progress || ''}`).join('|'),
    ].join('~');
    if (sig === _sidebarRenderSig) return;
    _sidebarRenderSig = sig;

    const countEl = document.getElementById('sessions-count');
    if (countEl) {
        countEl.textContent = String(entries.length);
        countEl.hidden = entries.length === 0;
    }

    if (entries.length === 0) {
        sessionsList.innerHTML = `<div class="empty-state">${emptySidebarText()}</div>`;
        return;
    }

    sessionsList.innerHTML = '';
    entries.forEach(entry => {
        sessionsList.appendChild(entry.type === 'workflow'
            ? buildWorkflowRow(entry)
            : buildSessionRow(entry.session));
    });
    applySessionActivity();
}

function buildSessionRow(session) {
    const div = document.createElement('div');
    div.className = 'session-item';
    div.dataset.sessionId = session.session_id;
    const isSelected = selectedSessions.has(session.session_id);
    if (isSelected) {
        div.classList.add('selected');
    }
    if (currentSession && currentSession.session_id === session.session_id) {
        div.classList.add('active');
    }

    // 多选模式：添加选择框
    if (isMultiSelectMode) {
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.className = 'session-checkbox';
        checkbox.checked = isSelected;
        checkbox.addEventListener('click', (e) => {
            e.stopPropagation();
            if (checkbox.checked) {
                selectedSessions.add(session.session_id);
            } else {
                selectedSessions.delete(session.session_id);
            }
            updateFooterToolbar();
            div.classList.toggle('selected', checkbox.checked);
        });
        div.appendChild(checkbox);
    }

    // 展示名由后端统一给出（core/session.py 的 session_display_name），
    // 保证 Web 与 QQ 的 /session 列表口径一致；缺失时退回本地兜底。
    const displayName = session.display_name || session.name || session.preview || '未命名';
    const preview = document.createElement('div');
    preview.className = 'session-preview';
    // 归属小图标：自己的=勾选人形，他人=人形，未归属=问号；文字只放 title。
    const ownerState = session.owner_mine === true
        ? 'mine'
        : (session.owner_mine === false ? 'others' : 'unowned');
    const ownerLabel = session.owner_mine === false
        ? (session.owner_user_label || session.owner_node_name || session.owner_node_id || '他人')
        : (session.owner_mine === null ? '未归属' : '我的会话');
    const ownerIcon = ownerState === 'mine'
        ? '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="5" r="2.2"/><path d="M1.8 13.2c.5-2.2 2.1-3.4 4.2-3.4 1.5 0 2.7.6 3.4 1.8"/><path d="M11 8.6l1.4 1.4 2.4-2.4"/></svg>'
        : (ownerState === 'others'
            ? '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="5" r="2.4"/><path d="M3 13.2c.6-2.5 2.5-3.8 5-3.8s4.4 1.3 5 3.8"/></svg>'
            : '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="6"/><path d="M6.2 6.2a1.9 1.9 0 1 1 3.1 1.5c-.6.5-1.1.8-1.1 1.6"/><circle cx="8" cy="11.6" r=".7" fill="currentColor" stroke="none"/></svg>');
    const ownerBadge = document.createElement('span');
    ownerBadge.className = `session-owner-badge ${ownerState}`;
    ownerBadge.title = ownerLabel;
    ownerBadge.dataset.ownerTitle = ownerLabel;
    ownerBadge.innerHTML = ownerIcon;
    preview.appendChild(ownerBadge);
    // 通道徽标：只标非 Web 来源（QQ/微信/邮件/定时），网页会话不占位
    const channelLabel = SESSION_CHANNEL_LABELS[session.channel];
    if (channelLabel && session.channel !== 'web') {
        const badge = document.createElement('span');
        badge.className = 'session-channel-badge';
        badge.textContent = channelLabel;
        preview.appendChild(badge);
    }
    const titleText = document.createElement('span');
    titleText.className = 'session-title-text';
    titleText.textContent = displayName;
    preview.appendChild(titleText);
    div.appendChild(preview);

    if (!isMultiSelectMode) {
        // 非多选模式：添加三点菜单按钮
        const menuBtn = document.createElement('button');
        menuBtn.className = 'session-menu-btn';
        menuBtn.innerHTML = '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor"><circle cx="8" cy="3" r="1.5"/><circle cx="8" cy="8" r="1.5"/><circle cx="8" cy="13" r="1.5"/></svg>';
        menuBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            toggleSessionItemMenu(session, menuBtn);
        });
        div.appendChild(menuBtn);
        div.addEventListener('click', () => loadSession(session.session_id));
    } else {
        // 多选模式：点击整行切换选中
        div.addEventListener('click', () => {
            const cb = div.querySelector('.session-checkbox');
            cb.checked = !cb.checked;
            if (cb.checked) {
                selectedSessions.add(session.session_id);
            } else {
                selectedSessions.delete(session.session_id);
            }
            updateFooterToolbar();
            div.classList.toggle('selected', cb.checked);
        });
    }

    return div;
}

function buildWorkflowRow(entry) {
    const div = document.createElement('div');
    div.className = 'session-item wf-item';
    const isSelected = selectedWorkflows.has(entry.id);
    if (isSelected) {
        div.classList.add('selected');
    }
    if (window.WorkflowPane && typeof WorkflowPane.getCurrentWorkflowId === 'function'
            && WorkflowPane.getCurrentWorkflowId() === entry.id) {
        div.classList.add('active');
    }

    if (isMultiSelectMode) {
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.className = 'session-checkbox';
        checkbox.checked = isSelected;
        checkbox.addEventListener('click', (e) => {
            e.stopPropagation();
            toggleWorkflowSelection(entry.id, checkbox.checked, div);
        });
        div.appendChild(checkbox);
    }

    const dot = document.createElement('span');
    const statusClass = entry.status === 'completed' ? 'done' : (entry.status || 'idle');
    dot.className = 'wf-row-dot wf-status-' + statusClass;
    dot.textContent = '●';
    div.appendChild(dot);

    const preview = document.createElement('div');
    preview.className = 'session-preview';
    // 归属小图标（与工作流/会话共用同一套样式）：明确谁能修改
    if (entry.owner_mine === true || entry.owner_mine === false) {
        const ownerState = entry.owner_mine ? 'mine' : 'others';
        const badge = document.createElement('span');
        badge.className = `session-owner-badge ${ownerState}`;
        badge.title = entry.owner_mine
            ? '我的工作流'
            : `${entry.owner_label || '他人'} 的工作流（可复制后修改）`;
        badge.innerHTML = ownerState === 'mine'
            ? '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="5" r="2.2"/><path d="M1.8 13.2c.5-2.2 2.1-3.4 4.2-3.4 1.5 0 2.7.6 3.4 1.8"/><path d="M11 8.6l1.4 1.4 2.4-2.4"/></svg>'
            : '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="5" r="2.4"/><path d="M3 13.2c.6-2.5 2.5-3.8 5-3.8s4.4 1.3 5 3.8"/></svg>';
        preview.appendChild(badge);
    }
    preview.appendChild(document.createTextNode(entry.name));
    div.appendChild(preview);

    if (entry.progress) {
        const progress = document.createElement('span');
        progress.className = 'wf-row-progress';
        progress.textContent = entry.progress;
        div.appendChild(progress);
    }

    if (!isMultiSelectMode) {
        const menuBtn = document.createElement('button');
        menuBtn.className = 'session-menu-btn';
        menuBtn.title = '更多';
        menuBtn.innerHTML = '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor"><circle cx="8" cy="3" r="1.5"/><circle cx="8" cy="8" r="1.5"/><circle cx="8" cy="13" r="1.5"/></svg>';
        menuBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            toggleWorkflowItemMenu(entry, menuBtn);
        });
        div.appendChild(menuBtn);
        div.addEventListener('click', () => {
            if (window.WorkflowPane) WorkflowPane.openWorkflowById(entry.id);
        });
    } else {
        div.addEventListener('click', () => {
            const cb = div.querySelector('.session-checkbox');
            cb.checked = !cb.checked;
            toggleWorkflowSelection(entry.id, cb.checked, div);
        });
    }

    return div;
}

function toggleWorkflowSelection(workflowId, checked, rowEl) {
    if (checked) selectedWorkflows.add(workflowId);
    else selectedWorkflows.delete(workflowId);
    updateFooterToolbar();
    if (rowEl) rowEl.classList.toggle('selected', checked);
}

// 保存的原始 footer 内容
let _footerOriginalHTML = null;

// 多选时把批量操作面板移到文件列表上方，普通状态放回侧栏底部
function setFooterAboveFiles(above) {
    const footer = document.querySelector('.sidebar-footer');
    const files = document.getElementById('files-section');
    if (!footer || !files || !footer.parentElement) return;
    const parent = footer.parentElement;
    if (above) {
        if (footer.nextElementSibling !== files) parent.insertBefore(footer, files);
    } else if (footer !== parent.lastElementChild) {
        parent.appendChild(footer);
    }
}

// 更新底部工具条（复用 footer-content）
function updateFooterToolbar() {
    setFooterAboveFiles(isMultiSelectMode);
    const footerContent = document.getElementById('footer-content');
    if (isMultiSelectMode) {
        const count = selectedSessions.size + selectedWorkflows.size;
        const hideLabel = showHiddenSessions ? '取消隐藏' : '隐藏';
        // 青少年模式：批量删除硬禁（按钮隐藏）；批量隐藏受 deny_hide 约束
        const teenOn = window.teenStatus && window.teenStatus.enabled;
        const teenUnlocked = window.teenStatus && window.teenStatus.unlocked;
        const teenHideDenied = teenOn && !teenUnlocked &&
            (window.teenStatus.policy || {}).deny_hide;
        footerContent.innerHTML = `
            ${teenHideDenied && showHiddenSessions ? '' : `<button id="footer-batch-hide" class="btn btn-small" ${count === 0 ? 'disabled' : ''}>${hideLabel}</button>`}
            ${teenOn ? '' : `<button id="footer-batch-delete" class="btn btn-small btn-danger" ${count === 0 ? 'disabled' : ''}>删除</button>`}
            <button id="footer-exit-multi" class="btn btn-small">取消</button>
        `;
        const batchHideBtn = document.getElementById('footer-batch-hide');
        if (batchHideBtn) batchHideBtn.addEventListener('click', batchHideUnhide);
        const batchDeleteBtn = document.getElementById('footer-batch-delete');
        if (batchDeleteBtn) batchDeleteBtn.addEventListener('click', batchDelete);
        document.getElementById('footer-exit-multi').addEventListener('click', exitMultiSelect);
    } else if (_footerOriginalHTML !== null) {
        footerContent.innerHTML = _footerOriginalHTML;
        _footerOriginalHTML = null;
        // 恢复后重新绑定主题切换按钮
        const toggleBtn = document.getElementById('theme-toggle-btn');
        if (toggleBtn) toggleBtn.addEventListener('click', toggleTheme);
    }
}

// 退出多选模式
function exitMultiSelect() {
    isMultiSelectMode = false;
    selectedSessions.clear();
    selectedWorkflows.clear();
    newSessionBtn.style.display = '';
    updateFooterToolbar();
    renderSidebarList();
}

// ── 菜单图标：与工作区菜单同一套 16px 线性图标 ──
const MENU_SVG_ATTRS = 'class="session-menu-icon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"';
function menuIcon(body) { return `<svg ${MENU_SVG_ATTRS}>${body}</svg>`; }
const MENU_ICONS = {
    rename: menuIcon('<path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/>'),
    hide: menuIcon('<path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/>'),
    show: menuIcon('<path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/>'),
    fork: menuIcon('<line x1="6" y1="3" x2="6" y2="15"/><circle cx="18" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M18 9a9 9 0 0 1-9 9"/>'),
    about: menuIcon('<circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/>'),
    export: menuIcon('<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>'),
    share: menuIcon('<circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><line x1="8.59" y1="13.51" x2="15.42" y2="17.49"/><line x1="15.41" y1="6.51" x2="8.59" y2="10.49"/>'),
    delete: menuIcon('<polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><line x1="10" y1="11" x2="10" y2="17"/><line x1="14" y1="11" x2="14" y2="17"/>'),
    import: menuIcon('<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/>'),
    users: menuIcon('<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>'),
    multi: menuIcon('<polyline points="9 11 12 14 22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/>'),
};

// 切换单个会话项的右键菜单
function toggleSessionItemMenu(session, btn) {
    // 同一个会话的菜单已打开时，再按一次关闭
    const existing = document.querySelector(
        `.session-dropdown[data-session-menu="${session.session_id}"]`);
    if (existing) {
        existing.remove();
        return;
    }
    // 关闭其它会话已打开的菜单
    document.querySelectorAll('.session-dropdown').forEach(menu => menu.remove());

    // 创建新的下拉菜单
    const dropdown = document.createElement('div');
    dropdown.className = 'session-dropdown show';
    dropdown.dataset.sessionMenu = session.session_id;

    // 青少年模式：删除（硬禁）与分享/隐藏（策略禁）不渲染，避免点了才报错
    const teenOn = window.teenStatus && window.teenStatus.enabled;
    const teenUnlocked = window.teenStatus && window.teenStatus.unlocked;
    const teenPolicy = (teenOn && window.teenStatus.policy) || {};
    const hideLabel = session.hidden ? '取消隐藏' : '隐藏会话';
    const showDelete = !teenOn;
    const showShare = !teenOn || !teenPolicy.deny_share || teenUnlocked;
    const showHide = !teenOn || (!session.hidden && (!teenPolicy.deny_hide || teenUnlocked)) || session.hidden;
    // 分组：编辑与信息 · 可见性与分享 · 危险操作，组间用分隔线隔开（与工作区菜单同规格）
    const infoItems = [
        `<div class="session-dropdown-item" data-action="rename">${MENU_ICONS.rename}<span>修改名称</span></div>`,
        `<div class="session-dropdown-item" data-action="fork">${MENU_ICONS.fork}<span>分支会话</span></div>`,
        `<div class="session-dropdown-item" data-action="about">${MENU_ICONS.about}<span>关于会话</span></div>`,
    ];
    const shareItems = [
        showHide ? `<div class="session-dropdown-item" data-action="hide">${session.hidden ? MENU_ICONS.show : MENU_ICONS.hide}<span>${hideLabel}</span></div>` : '',
        showShare ? `<div class="session-dropdown-item" data-action="export">${MENU_ICONS.export}<span>导出会话</span></div>` : '',
        showShare ? `<div class="session-dropdown-item" data-action="share">${MENU_ICONS.share}<span>分享会话</span></div>` : '',
    ].filter(Boolean);
    const dangerItems = showDelete
        ? [`<div class="session-dropdown-item" data-action="delete">${MENU_ICONS.delete}<span>删除会话</span></div>`]
        : [];
    dropdown.innerHTML = [infoItems, shareItems, dangerItems]
        .filter(group => group.length)
        .map(group => group.join(''))
        .join('<div class="session-dropdown-sep" role="separator"></div>');

    // 添加菜单项点击事件
    dropdown.querySelectorAll('.session-dropdown-item').forEach(item => {
        item.addEventListener('click', (e) => {
            e.stopPropagation();
            handleSessionAction(session, item.dataset.action);
            dropdown.remove();
        });
    });

    openAnchoredMenu(dropdown, btn, true);

    // 添加全局点击事件关闭菜单
    setTimeout(() => {
        document.addEventListener('click', closeSessionMenus, { once: true });
    }, 0);
}

// 关闭所有会话菜单
function closeSessionMenus() {
    document.querySelectorAll('.session-dropdown').forEach(menu => menu.remove());
}

// 工作流条目的菜单（与会话菜单同一套样式；运行入口在工作流面板头部）
function toggleWorkflowItemMenu(entry, btn) {
    const existing = document.querySelector(
        `.session-dropdown[data-workflow-menu="${entry.id}"]`);
    if (existing) {
        existing.remove();
        return;
    }
    document.querySelectorAll('.session-dropdown').forEach(menu => menu.remove());

    const dropdown = document.createElement('div');
    dropdown.className = 'session-dropdown show';
    dropdown.dataset.workflowMenu = entry.id;
    const hideLabel = entry.hidden ? '取消隐藏' : '隐藏工作流';
    const ownItems = entry.owner_mine === false
        ? ''
        : `<div class="session-dropdown-item" data-wf-action="hide">${entry.hidden ? MENU_ICONS.show : MENU_ICONS.hide}<span>${hideLabel}</span></div>
           <div class="session-dropdown-item" data-wf-action="delete">${MENU_ICONS.delete}<span>删除工作流</span></div>`;
    dropdown.innerHTML = `
        <div class="session-dropdown-item" data-wf-action="about">${MENU_ICONS.about}<span>关于工作流</span></div>
        <div class="session-dropdown-sep" role="separator"></div>
        ${ownItems}
        <div class="session-dropdown-item" data-wf-action="fork">${MENU_ICONS.fork}<span>复制工作流</span></div>
        <div class="session-dropdown-item" data-wf-action="export">${MENU_ICONS.export}<span>导出工作流</span></div>
    `;

    dropdown.querySelectorAll('.session-dropdown-item').forEach(item => {
        item.addEventListener('click', (e) => {
            e.stopPropagation();
            const action = item.dataset.wfAction;
            dropdown.remove();
            if (action === 'about') {
                if (window.WorkflowAbout) window.WorkflowAbout.open(entry.id);
                return;
            }
            if (!window.WorkflowPane) return;
            if (action === 'hide') WorkflowPane.setHidden(entry.id, !entry.hidden);
            else if (action === 'fork') WorkflowPane.forkWorkflow(entry.id);
            else if (action === 'export') WorkflowPane.exportWorkflow(entry.id);
            else if (action === 'delete') WorkflowPane.removeWorkflow(entry.id);
        });
    });

    openAnchoredMenu(dropdown, btn, true);
    setTimeout(() => {
        document.addEventListener('click', closeSessionMenus, { once: true });
    }, 0);
}

// 会话导出（zip 归档，可再导入）
async function exportSession(session) {
    if (!currentWorkspace) return;
    try {
        const response = await fetch(`/api/workspaces/${currentWorkspace.uuid}/sessions/${session.session_id}/export`);
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const blob = await response.blob();
        const name = session.name || session.display_name || '会话';
        downloadBlob(blob, `${name}.zip`);
        showToast('会话已导出');
    } catch (error) {
        showToast('导出失败：' + (error.message || '未知错误'));
    }
}

function downloadBlob(blob, filename) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = String(filename).replace(/[<>:"/\\|?*]/g, '_');
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// 新建：跟随侧栏当前类型（会话 / 工作流）
function handleNewButton() {
    if (sidebarFilter === 'workflow') {
        if (window.WorkflowPane) WorkflowPane.newWorkflow();
        return;
    }
    createNewSession();
}

// 导入：跟随侧栏当前类型，不再按文件内容识别
async function handleImportFile(file) {
    if (!currentWorkspace) return;
    if (sidebarFilter === 'workflow') {
        if (window.WorkflowPane) await WorkflowPane.importFile(file);
        return;
    }
    const lower = String(file.name || '').toLowerCase();
    let isZip = lower.endsWith('.zip');
    if (!isZip) {
        try {
            const head = new Uint8Array(await file.slice(0, 2).arrayBuffer());
            isZip = head.length === 2 && head[0] === 0x50 && head[1] === 0x4b;
        } catch (e) { isZip = false; }
    }
    if (isZip) {
        await importSessionZip(file);
        return;
    }
    let data;
    try {
        data = JSON.parse(await file.text());
    } catch (e) {
        showToast('不是有效的会话文件');
        return;
    }
    if (!data || !Array.isArray(data.messages)) {
        showToast('不是有效的会话文件');
        return;
    }
    await importSessionData(data);
}

async function importSessionZip(file) {
    try {
        const form = new FormData();
        form.append('file', file, file.name || 'session.zip');
        const response = await fetch(`/api/workspaces/${currentWorkspace.uuid}/sessions/import`, {
            method: 'POST',
            body: form,
        });
        const result = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(result.detail || (`HTTP ${response.status}`));
        showToast(`已导入会话「${result.name || '会话'}」`);
        await loadSessions();
        await loadSession(result.session_id);
    } catch (error) {
        showToast('导入失败：' + (error.message || '未知错误'));
    }
}

async function importSessionData(data) {
    try {
        const response = await fetch(`/api/workspaces/${currentWorkspace.uuid}/sessions/import`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name: data.name, messages: data.messages })
        });
        const result = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(result.detail || (`HTTP ${response.status}`));
        showToast(`已导入会话「${result.name || '会话'}」`);
        await loadSessions();
        await loadSession(result.session_id);
    } catch (error) {
        showToast('导入失败：' + (error.message || '未知错误'));
    }
}

// 把下拉菜单挂到 body 并用 fixed 定位：
// 侧栏分区是 overflow:hidden，菜单挂在分区内会被文件区裁剪/遮挡
function openAnchoredMenu(dropdown, anchorEl, alignRight = false) {
    document.body.appendChild(dropdown);
    const rect = anchorEl.getBoundingClientRect();
    const margin = 6;
    dropdown.style.position = 'fixed';
    dropdown.style.right = 'auto';
    dropdown.style.left = '0px';
    dropdown.style.top = '0px';
    const width = dropdown.offsetWidth || 160;
    const height = dropdown.offsetHeight || 0;
    let left = alignRight ? rect.right - width : rect.left;
    left = Math.max(margin, Math.min(left, window.innerWidth - width - margin));
    let top = rect.bottom + margin;
    if (top + height > window.innerHeight - margin) {
        top = Math.max(margin, rect.top - height - margin);
    }
    dropdown.style.left = left + 'px';
    dropdown.style.top = top + 'px';
}

// 滚动关闭菜单：全局注册一次，避免每次打开菜单都新增一次性监听器
window.addEventListener('scroll', closeSessionMenus, { capture: true, passive: true });

// 切换会话面板头部菜单（活跃/隐藏切换 + 多选切换）
function toggleSessionPanelMenu(e) {
    e.stopPropagation();
    // 关闭已有的面板菜单
    const existing = document.querySelector('.panel-menu-dropdown');
    if (existing) {
        existing.remove();
        return;
    }

    const dropdown = document.createElement('div');
    dropdown.className = 'session-dropdown panel-menu-dropdown show';

    const viewLabel = showHiddenSessions ? '退出隐藏' : '显示隐藏项';
    const multiLabel = isMultiSelectMode ? '退出多选' : '多选';
    const ownerLabel = sessionOwnerScope === 'all'
        ? '只看我的'
        : (sessionOwnerScope === 'mine' ? '只看他人' : '显示全部');

    dropdown.innerHTML = `
        <div class="session-dropdown-item" data-panel-action="import">${MENU_ICONS.import}<span>导入</span></div>
        <div class="session-dropdown-item" data-panel-action="toggle-owner">${MENU_ICONS.users}<span>${ownerLabel}</span></div>
        <div class="session-dropdown-item" data-panel-action="toggle-view">${showHiddenSessions ? MENU_ICONS.hide : MENU_ICONS.show}<span>${viewLabel}</span></div>
        <div class="session-dropdown-item" data-panel-action="toggle-multi">${MENU_ICONS.multi}<span>${multiLabel}</span></div>
    `;

    dropdown.querySelectorAll('.session-dropdown-item').forEach(item => {
        item.addEventListener('click', (ev) => {
            ev.stopPropagation();
            const action = item.dataset.panelAction;
            dropdown.remove();
            if (action === 'import') {
                document.getElementById('session-import-input')?.click();
            } else if (action === 'toggle-owner') {
                sessionOwnerScope = sessionOwnerScope === 'all'
                    ? 'mine'
                    : (sessionOwnerScope === 'mine' ? 'others' : 'all');
                loadSessions();
            } else if (action === 'toggle-view') {
                showHiddenSessions = !showHiddenSessions;
                renderSidebarList();
            } else if (action === 'toggle-multi') {
                if (isMultiSelectMode) {
                    exitMultiSelect();
                } else {
                    isMultiSelectMode = true;
                    selectedSessions.clear();
                    selectedWorkflows.clear();
                    newSessionBtn.style.display = 'none';
                    // 保存 footer 原始内容
                    const footerContent = document.getElementById('footer-content');
                    _footerOriginalHTML = footerContent.innerHTML;
                    updateFooterToolbar();
                    renderSidebarList();
                }
            }
        });
    });

    openAnchoredMenu(dropdown, sessionMenuBtn, false);

    setTimeout(() => {
        document.addEventListener('click', () => dropdown.remove(), { once: true });
    }, 0);
}

// 批量隐藏/取消隐藏（会话走 batch 接口，工作流逐个改 hidden 字段）
async function batchHideUnhide() {
    if (!currentWorkspace || selectedSessions.size + selectedWorkflows.size === 0) return;
    const action = showHiddenSessions ? 'unhide' : 'hide';
    try {
        if (selectedSessions.size) {
            await fetch(`/api/workspaces/${currentWorkspace.uuid}/sessions/batch`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ session_ids: [...selectedSessions], action })
            });
        }
        for (const workflowId of selectedWorkflows) {
            await fetch(`/api/workspaces/${currentWorkspace.uuid}/workflows/${encodeURIComponent(workflowId)}/hidden`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ hidden: action === 'hide' })
            });
        }
        selectedSessions.clear();
        selectedWorkflows.clear();
        await loadSessions();
        if (window.WorkflowPane) await WorkflowPane.refresh();
    } catch (error) {
        console.error('Batch hide/unhide failed:', error);
    }
}

// 批量删除（会话走 batch 接口，工作流逐个删除）
async function batchDelete() {
    const count = selectedSessions.size + selectedWorkflows.size;
    if (count === 0) return;
    if (!confirm(`确定删除 ${count} 个项目？此操作不可恢复。`)) return;
    const deletingCurrentSession = currentSession && selectedSessions.has(currentSession.session_id);
    const deletingCurrentWorkflow = window.WorkflowPane
        && selectedWorkflows.has(WorkflowPane.getCurrentWorkflowId());
    try {
        let sessionFailures = [];
        if (selectedSessions.size) {
            const resp = await fetch(`/api/workspaces/${currentWorkspace.uuid}/sessions/batch`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ session_ids: [...selectedSessions], action: 'delete' })
            });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) {
                showToast('批量删除失败：' + (data.detail || data.message || `HTTP ${resp.status}`));
                return;
            }
            sessionFailures = (data.results || []).filter(item => !item.success);
        }
        let failed = 0;
        for (const workflowId of selectedWorkflows) {
            const response = await fetch(`/api/workspaces/${currentWorkspace.uuid}/workflows/${encodeURIComponent(workflowId)}`, {
                method: 'DELETE'
            });
            if (!response.ok) failed += 1;
        }
        selectedSessions.clear();
        selectedWorkflows.clear();
        if (deletingCurrentSession) currentSession = null;
        if (deletingCurrentWorkflow) WorkflowPane.close();
        await loadSessions();
        if (window.WorkflowPane) await WorkflowPane.refresh();
        if (sessionFailures.length) {
            const first = sessionFailures[0];
            showToast(`${sessionFailures.length} 个会话删除失败：${first.error || '无权限'}`);
        }
        if (failed) showToast(`${failed} 个工作流删除失败（可能正在运行）`);
    } catch (error) {
        console.error('Batch delete failed:', error);
    }
}

// 处理会话操作
async function handleSessionAction(session, action) {
    if (!currentWorkspace) return;

    switch (action) {
        case 'rename':
            await renameSession(session);
            break;
        case 'hide':
            await toggleSessionHidden(session);
            break;
        case 'fork':
            await forkSession(session);
            break;
        case 'about':
            if (window.SessionAbout) window.SessionAbout.open(session);
            break;
        case 'export':
            await exportSession(session);
            break;
        case 'delete':
            await deleteSession(session);
            break;
        case 'share':
            shareSession(session);
            break;
    }
}

// 切换单个会话的隐藏状态
async function toggleSessionHidden(session) {
    try {
        const newHidden = !session.hidden;
        const response = await fetch(`/api/workspaces/${currentWorkspace.uuid}/sessions/${session.session_id}/hidden`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ hidden: newHidden })
        });
        if (response.ok) {
            session.hidden = newHidden;
            renderSidebarList();
        } else {
            const data = await response.json().catch(() => ({}));
            showToast('修改失败：' + (data.detail || data.message || `HTTP ${response.status}`));
        }
    } catch (error) {
        console.error('Failed to toggle hidden:', error);
        showToast('修改失败：' + (error.message || error));
    }
}

// 修改会话名称
async function renameSession(session) {
    const newName = prompt('请输入新的会话名称:', session.name || '');
    if (!newName || newName === session.name) return;

    try {
        const response = await fetch(`/api/workspaces/${currentWorkspace.uuid}/sessions/${session.session_id}/rename`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name: newName })
        });

        const result = await response.json().catch(() => ({}));
        if (response.ok && result.success) {
            // 更新当前会话的名称
            if (currentSession && currentSession.session_id === session.session_id) {
                currentSession.name = newName;
            }
            // 刷新会话列表
            await loadSessions();
        } else {
            showToast('修改失败：' + (result.detail || result.message || `HTTP ${response.status}`));
        }
    } catch (error) {
        console.error('修改会话名称失败:', error);
        showToast('修改失败：' + (error.message || error));
    }
}

// 分支会话：克隆当前 master 会话的已完成回合上下文
async function forkSession(session) {
    if (!currentWorkspace) return;
    const next = prompt('下一阶段要执行什么？（留空只创建分支，不自动执行）', '');
    if (next === null) return;
    showToast('正在创建分支会话…');
    try {
        const resp = await fetch(
            `/api/workspaces/${currentWorkspace.uuid}/sessions/${session.session_id}/fork`,
            {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ next_steps: next.trim() })
            }
        );
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
            showToast('交接失败: ' + (data.detail || '未知错误'));
            return;
        }
        await loadSessions();
        await loadSession(data.session_id);
        showToast('已创建分支会话');
    } catch (error) {
        console.error('分支会话失败:', error);
        showToast('分支失败: ' + error.message);
    }
}

// 删除会话
async function deleteSession(session) {
    if (!confirm(`确定要删除会话 "${session.preview || session.session_id}" 吗？`)) {
        return;
    }

    try {
        const response = await fetch(`/api/workspaces/${currentWorkspace.uuid}/sessions/${session.session_id}`, {
            method: 'DELETE'
        });
        const result = await response.json().catch(() => ({}));

        if (!response.ok) {
            const reason = result.detail || result.message || `HTTP ${response.status}`;
            showToast('删除失败：' + reason);
            return;
        }
        if (result.success) {
            // 如果删除的是当前会话，清空聊天区域
            if (currentSession && currentSession.session_id === session.session_id) {
                currentSession = null;
                if (window.PendingCards) PendingCards.clear();
                hideSuggestBar({ invalidate: true });
                savePosition({ session_id: '' });
                chatMessages.innerHTML = '<div class="empty-state">点击 + 新建会话开始</div>';
                sessionRunning = false;
                sessionBackground = { agents: 0, shells: 0, active: 0, items: [] };
                queuedItems = [];
                queuePaused = false;
                queueReason = '';
                updateComposerButtons();
                renderQueueBar();
            }
            // 重新加载会话列表
            await loadSessions();
        } else {
            showToast('删除失败：' + (result.detail || result.message || '未知错误'));
        }
    } catch (error) {
        console.error('删除会话失败:', error);
        showToast('删除失败：' + (error.message || error));
    }
}

// 分享会话链接
function shareSession(session) {
    if (!currentWorkspace) return;
    const url = `${window.location.origin}/s/${currentWorkspace.uuid}/${session.session_id}`;
    window.open(url, '_blank');
}

// Load session
async function loadSession(sessionId) {
    if (!currentWorkspace) return;

    if (window.CiliTTS) CiliTTS.stop();  // 切换会话：停止正在进行的朗读
    hideSuggestBar({ invalidate: true });  // 切换会话：收起推荐、作废在途请求
    if (window.ContextGauge) ContextGauge.close();  // 上下文面板随会话切换关闭
    const epoch = ++sessionLoadEpoch;
    const sessionKey = sessionKeyOf(currentWorkspace.uuid, sessionId);
    const sameSession = _renderedSessionKey === sessionKey;
    try {
        // 初始加载最近 50 条消息
        const response = await fetch(`/api/workspaces/${currentWorkspace.uuid}/sessions/${sessionId}?limit=50&offset=0`);
        if (!response.ok) return;  // 会话已被删除（其他页面/标签）：{detail} 不能当会话对象
        const session = await response.json();
        if (epoch !== sessionLoadEpoch) return;
        currentSession = session;
        // 记录普通会话，切回「会话」模式时用于恢复
        {
            const metadata = session.metadata || {};
            if (!metadata.workflow_panel) {
                _lastSessionModeSessionId = session.session_id;
            }
        }
        if (window.WorkflowPane && typeof WorkflowPane.openForSession === 'function') {
            try { await WorkflowPane.openForSession(session); } catch (e) { console.warn('WorkflowPane open failed', e); }
        }
        // 记录已加载的消息偏移量（从末尾算起）
        currentSessionLoadedOffset = session.messages.length;
        currentSessionHasMore = session.has_more;
        savePosition({ session_id: sessionId });

        console.log('Session switched to:', currentSession.session_id);

        if (window.AgentCardStore) {
            AgentCardStore.beginSession(sessionKey, { keepModels: sameSession });
        }

        // 事件流按工作区订阅（已连接则保持），切换会话不重建连接
        connectEventSource();

        // 输入状态统一由 updateComposerButtons 决定（没有可用工作流时保持禁用）
        isSending = false;
        isStopping = false;

        // Check if agent is running for this session（同时取队列快照）
        const statusResponse = await fetch(`/api/workspaces/${currentWorkspace.uuid}/sessions/${sessionId}/status`);
        const status = await statusResponse.json();
        if (epoch !== sessionLoadEpoch) return;
        sessionRunning = !!status.running;
        sessionBackground = status.background || { agents: 0, shells: 0, active: 0, items: [] };
        queuedItems = status.queue_items || [];
        queuePaused = !!status.queue_paused;
        queueReason = status.queue_reason || '';
        updateComposerButtons();
        refreshModelSelect();
        if (window.ContextGauge) ContextGauge.refresh();
        renderQueueBar();
        renderSidebarList();
        renderMessages(session.messages || []);
        if (window.PendingCards) {
            PendingCards.refresh(sessionId);
        }

        if (window.AgentCardStore) {
            AgentCardStore.reconcile();
            await AgentCardStore.mountRunning();
        }
        _renderedSessionKey = sessionKey;
    } catch (error) {
        console.error('Failed to load session:', error);
    }
}

// Render messages
// Create new session
async function createNewSession() {
    if (!currentWorkspace) {
        alert('请先选择工作区');
        return;
    }

    hideSuggestBar({ invalidate: true });  // 新建会话：收起推荐、作废在途请求
    try {
        const response = await fetch(`/api/workspaces/${currentWorkspace.uuid}/sessions`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name: '新会话' })
        });

        const session = await response.json();
        currentSession = session;
        _lastSessionModeSessionId = session.session_id;
        savePosition({ session_id: session.session_id });
        if (window.PendingCards) PendingCards.clear();

        await loadSessions();
        chatMessages.innerHTML = newSessionWelcomeHtml();

        // 重置当前会话相关的发送/停止状态（其他会话的在飞视图留在虚拟表里）
        if (window.AgentCardStore) {
            AgentCardStore.clear();
        }
        _renderedSessionKey = null;
        // 事件流按工作区订阅（已连接则保持）
        connectEventSource();
        chatInput.disabled = false;
        isSending = false;
        sessionRunning = false;
        sessionBackground = { agents: 0, shells: 0, active: 0, items: [] };
        queuedItems = [];
        queuePaused = false;
        queueReason = '';
        isStopping = false;
        updateComposerButtons();
        refreshModelSelect();
        if (window.ContextGauge) ContextGauge.refresh();
        renderQueueBar();
        chatInput.focus();
    } catch (error) {
        console.error('Failed to create session:', error);
        alert('创建会话失败');
    }
}

// ---------- Workspace Settings ----------
