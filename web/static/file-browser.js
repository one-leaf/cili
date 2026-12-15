// ── file-browser.js ── 目录浏览弹窗与文件插入浏览器（REST 封装见 file-api.js）
// 依赖 app.js 全局变量: currentWorkspace
// 依赖 utils.js 函数: getFileIcon, showToast, escapeHtml

// ── 文件管理器状态 ──
let directoryBrowserCallback = null;  // 目录浏览器回调

async function openDirectoryBrowser(initialPath, callback) {
    directoryBrowserCallback = callback;

    // 创建或获取弹窗
    let modal = document.getElementById('directory-browser-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'directory-browser-modal';
        modal.className = 'modal';
        modal.innerHTML = `
            <div class="modal-backdrop" onclick="closeDirectoryBrowser()"></div>
            <div class="modal-content" style="max-width: 500px;">
                <div class="modal-header">
                    <h2>选择目录</h2>
                    <button class="modal-close" onclick="closeDirectoryBrowser()">&times;</button>
                </div>
                <div class="modal-body">
                    <div class="dir-browser-path" id="dir-browser-current-path"></div>
                    <div class="dir-browser-list" id="dir-browser-list"></div>
                </div>
                <div class="modal-footer">
                    <button class="btn" onclick="closeDirectoryBrowser()">取消</button>
                    <button class="btn btn-primary" onclick="confirmDirectorySelection()">选择此目录</button>
                </div>
            </div>
        `;
        document.body.appendChild(modal);
    }

    modal.style.display = 'flex';
    await loadDirectory(initialPath || '');
}

async function loadDirectory(path) {
    const listEl = document.getElementById('dir-browser-list');
    const pathEl = document.getElementById('dir-browser-current-path');

    listEl.innerHTML = '<div class="dir-browser-loading">加载中...</div>';
    pathEl.textContent = path || '选择位置';

    try {
        const response = await fetch(`/api/fs/browse?path=${encodeURIComponent(path)}`);
        if (!response.ok) {
            throw new Error(`HTTP ${response.status}`);
        }

        const data = await response.json();

        // 更新当前路径显示
        pathEl.textContent = data.path || '选择位置';
        pathEl.dataset.currentPath = data.path || '';

        // 渲染目录列表
        listEl.innerHTML = '';

        // 显示 fallback 提示（原路径不存在，已跳转到上级目录）
        if (data.fallback) {
            const hintItem = document.createElement('div');
            hintItem.className = 'dir-browser-item dir-browser-hint';
            hintItem.style.color = '#e67e22';
            hintItem.style.fontStyle = 'italic';
            hintItem.textContent = data.fallback;
            listEl.appendChild(hintItem);
        }

        // 添加父目录按钮（如果有）
        if (data.parent !== null && data.parent !== undefined) {
            const parentItem = document.createElement('div');
            parentItem.className = 'dir-browser-item dir-browser-parent';
            parentItem.innerHTML = `<span>⬆️ ..</span>`;
            parentItem.onclick = () => loadDirectory(data.parent);
            listEl.appendChild(parentItem);
        }

        // 添加目录列表
        if (data.directories.length === 0) {
            const emptyItem = document.createElement('div');
            emptyItem.className = 'dir-browser-item dir-browser-empty';
            emptyItem.textContent = '（空目录）';
            listEl.appendChild(emptyItem);
        } else {
            for (const dir of data.directories) {
                const item = document.createElement('div');
                item.className = 'dir-browser-item';
                // Windows 驱动器根目录显示为驱动器名，其他目录显示文件夹名
                const displayName = dir.name.match(/^[A-Z]:\\$/) ? dir.name : `📁 ${dir.name}`;
                item.textContent = displayName;
                item.onclick = () => loadDirectory(dir.path);
                listEl.appendChild(item);
            }
        }
    } catch (err) {
        listEl.innerHTML = `<div class="dir-browser-error">加载失败: ${escapeHtml(err.message)}</div>`;
    }
}

function confirmDirectorySelection() {
    const pathEl = document.getElementById('dir-browser-current-path');
    const selectedPath = pathEl.dataset.currentPath || '';

    if (selectedPath && directoryBrowserCallback) {
        directoryBrowserCallback(selectedPath);
    }

    closeDirectoryBrowser();
}

function closeDirectoryBrowser() {
    const modal = document.getElementById('directory-browser-modal');
    if (modal) {
        modal.style.display = 'none';
    }
    directoryBrowserCallback = null;
}

// ── 添加菜单（+ 按钮弹出）：添加文件（工作区文件树）/ 添加技能 ──
// 依赖 app.js 全局变量: currentWorkspace, pendingAttachments
// 依赖 utils.js / chat.js 函数: escapeHtml, renderComposerAttachments, updateComposerButtons

let _attachMenuEl = null;

function openFileBrowser() {
    if (!_attachMenuEl) _buildAttachMenu();
    if (!_attachMenuEl) return;
    if (!_attachMenuEl.hidden) {
        _closeAttachMenu();
        return;
    }
    if (!currentWorkspace) {
        alert('请先选择工作区');
        return;
    }
    _attachMenuEl.hidden = false;
    _collapseAttachSections();
    _attachOpenView = '';
    _attachMenuEl.querySelectorAll('.attach-menu-search').forEach(i => { i.value = ''; });
}

function _closeAttachMenu() {
    if (_attachMenuEl) _attachMenuEl.hidden = true;
}

function _buildAttachMenu() {
    const wrap = document.querySelector('.chat-input-wrap');
    if (!wrap) return;
    const el = document.createElement('div');
    el.id = 'attach-menu';
    el.className = 'attach-menu';
    el.hidden = true;
    el.innerHTML = `
        <button type="button" class="attach-menu-item" data-open="files">
            <span>添加文件</span><span class="attach-menu-chevron">›</span>
        </button>
        <button type="button" class="attach-menu-item" data-open="skills">
            <span>添加技能</span><span class="attach-menu-chevron">›</span>
        </button>
        <div class="attach-submenu" hidden>
            <div class="attach-menu-sub" data-sub="files" hidden>
                <input type="text" class="attach-menu-search" data-search="files"
                       placeholder="搜索工作区文件" autocomplete="off">
                <div class="attach-menu-list" id="attach-files-list"></div>
            </div>
            <div class="attach-menu-sub" data-sub="skills" hidden>
                <input type="text" class="attach-menu-search" data-search="skills"
                       placeholder="搜索技能" autocomplete="off">
                <div class="attach-menu-list" id="attach-skills-list"></div>
            </div>
        </div>
    `;
    wrap.appendChild(el);
    _attachMenuEl = el;

    el.addEventListener('click', (e) => {
        const openBtn = e.target.closest('[data-open]');
        if (openBtn) _toggleAttachSection(openBtn.dataset.open);
    });

    el.querySelectorAll('.attach-menu-search').forEach(input => {
        input.addEventListener('input', () => {
            if (input.dataset.search === 'files') _onAttachFileSearch(input.value);
            else _filterAttachSkills(input.value);
        });
        input.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                e.preventDefault();
                _closeAttachMenu();
            }
        });
    });

    document.addEventListener('mousedown', (e) => {
        if (!_attachMenuEl || _attachMenuEl.hidden) return;
        if (_attachMenuEl.contains(e.target)) return;
        if (e.target.closest('#insert-file-btn')) return;
        _closeAttachMenu();
    });
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && _attachMenuEl && !_attachMenuEl.hidden) {
            _closeAttachMenu();
        }
    });
}

// 主菜单常驻；点击主项在右侧二级菜单中打开对应内容（同时只开一项）
let _attachOpenView = '';

function _collapseAttachSections() {
    if (!_attachMenuEl) return;
    const submenu = _attachMenuEl.querySelector('.attach-submenu');
    if (submenu) submenu.hidden = true;
    _attachMenuEl.querySelectorAll('.attach-menu-sub').forEach(s => { s.hidden = true; });
    _attachMenuEl.querySelectorAll('.attach-menu-item[data-open]').forEach(b => {
        b.classList.remove('active');
    });
}

function _toggleAttachSection(view) {
    if (!_attachMenuEl) return;
    const isOpen = _attachOpenView === view;
    _collapseAttachSections();
    if (isOpen) {
        _attachOpenView = '';
        return;
    }
    _attachOpenView = view;
    const submenu = _attachMenuEl.querySelector('.attach-submenu');
    const sub = _attachMenuEl.querySelector(`.attach-menu-sub[data-sub="${view}"]`);
    const btn = _attachMenuEl.querySelector(`.attach-menu-item[data-open="${view}"]`);
    if (!submenu || !sub) return;
    submenu.hidden = false;
    sub.hidden = false;
    if (btn) btn.classList.add('active');
    const search = sub.querySelector('.attach-menu-search');
    if (search) {
        search.value = '';
        search.focus();
    }
    if (view === 'files') {
        clearTimeout(_attachFileSearchTimer);
        _loadAttachFilesRoot();
    } else if (view === 'skills') {
        _loadAttachSkills();
    }
}

// ── 文件菜单：仅工作区内的目录 + 文件（目录可展开，文件点击即添加）──

let _attachFilesSeq = 0;
let _attachFileSearchTimer = null;

async function _fetchAttachDir(uuid, path) {
    const resp = await fetch(`/api/files?workspace_uuid=${encodeURIComponent(uuid)}&path=${encodeURIComponent(path)}`);
    if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${resp.status}`);
    }
    return resp.json();
}

async function _loadAttachFilesRoot() {
    const listEl = document.getElementById('attach-files-list');
    if (!listEl || !currentWorkspace) return;
    const seq = ++_attachFilesSeq;
    listEl.innerHTML = '<div class="attach-menu-empty">加载中...</div>';
    try {
        const data = await _fetchAttachDir(currentWorkspace.uuid, '');
        if (seq !== _attachFilesSeq) return;
        listEl.innerHTML = '';
        _renderAttachFileItems(listEl, data.items || [], 0, currentWorkspace.uuid);
        if ((data.items || []).length === 0) {
            listEl.innerHTML = '<div class="attach-menu-empty">（工作区为空）</div>';
        }
    } catch (err) {
        if (seq !== _attachFilesSeq) return;
        listEl.innerHTML = `<div class="attach-menu-error">加载失败: ${escapeHtml(err.message)}</div>`;
    }
}

function _renderAttachFileItems(container, items, depth, uuid) {
    for (const item of items) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'attach-menu-item';
        btn.style.setProperty('--depth', String(depth));
        const nameEl = document.createElement('span');
        nameEl.className = 'attach-item-name';
        if (item.is_file) {
            nameEl.textContent = `📄 ${item.name}`;
            btn.title = item.path;
            btn.appendChild(nameEl);
            btn.addEventListener('click', () => attachFilePath(item.path));
            container.appendChild(btn);
        } else {
            btn.classList.add('attach-menu-dir');
            const arrow = document.createElement('span');
            arrow.className = 'attach-dir-arrow';
            // 与左侧文件树的展开箭头同款（14px 描边 SVG）
            arrow.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" '
                + 'stroke="currentColor" stroke-width="2"><polyline points="9 18 15 12 9 6"/></svg>';
            nameEl.textContent = `📁 ${item.name}`;
            btn.appendChild(arrow);
            btn.appendChild(nameEl);
            const children = document.createElement('div');
            children.className = 'attach-menu-children';
            children.hidden = true;
            btn.addEventListener('click', () => _toggleAttachDir(btn, children, uuid, item.path, depth));
            container.appendChild(btn);
            container.appendChild(children);
        }
    }
}

async function _toggleAttachDir(btn, children, uuid, path, depth) {
    if (btn.classList.contains('open')) {
        btn.classList.remove('open');
        children.hidden = true;
        return;
    }
    btn.classList.add('open');
    children.hidden = false;
    if (children.dataset.loaded === '1') return;
    children.innerHTML = '<div class="attach-menu-empty">加载中...</div>';
    try {
        const data = await _fetchAttachDir(uuid, path);
        children.innerHTML = '';
        const items = data.items || [];
        if (items.length === 0) {
            children.innerHTML = '<div class="attach-menu-empty">（空目录）</div>';
        } else {
            _renderAttachFileItems(children, items, depth + 1, uuid);
        }
        children.dataset.loaded = '1';
    } catch (err) {
        children.innerHTML = `<div class="attach-menu-error">加载失败: ${escapeHtml(err.message)}</div>`;
    }
}

function _onAttachFileSearch(value) {
    clearTimeout(_attachFileSearchTimer);
    _attachFileSearchTimer = setTimeout(() => _searchAttachFiles(value), 200);
}

async function _searchAttachFiles(query) {
    const listEl = document.getElementById('attach-files-list');
    if (!listEl || !currentWorkspace) return;
    const q = (query || '').trim();
    if (!q) {
        _loadAttachFilesRoot();
        return;
    }
    const seq = ++_attachFilesSeq;
    listEl.innerHTML = '<div class="attach-menu-empty">搜索中...</div>';
    try {
        const resp = await fetch(
            `/api/files/search?workspace_uuid=${encodeURIComponent(currentWorkspace.uuid)}&q=${encodeURIComponent(q)}`);
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();
        if (seq !== _attachFilesSeq) return;
        listEl.innerHTML = '';
        const items = data.items || [];
        if (items.length === 0) {
            listEl.innerHTML = '<div class="attach-menu-empty">未找到匹配文件</div>';
            return;
        }
        for (const item of items) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'attach-menu-item';
            btn.title = item.path;
            const nameEl = document.createElement('span');
            nameEl.className = 'attach-item-name';
            nameEl.textContent = `📄 ${item.name}`;
            const pathEl = document.createElement('span');
            pathEl.className = 'attach-item-path';
            pathEl.textContent = item.path;
            btn.appendChild(nameEl);
            btn.appendChild(pathEl);
            btn.addEventListener('click', () => attachFilePath(item.path));
            listEl.appendChild(btn);
        }
        if (data.truncated) {
            const hint = document.createElement('div');
            hint.className = 'attach-menu-empty';
            hint.textContent = '结果过多，仅显示前 200 条';
            listEl.appendChild(hint);
        }
    } catch (err) {
        if (seq !== _attachFilesSeq) return;
        listEl.innerHTML = `<div class="attach-menu-error">搜索失败: ${escapeHtml(err.message)}</div>`;
    }
}

// 工作区内的文件返回相对路径（/ 分隔，与拖放上传一致），工作区外返回绝对路径
function filePathToInsert(absPath) {
    const wsDir = currentWorkspace && currentWorkspace.directory;
    if (!wsDir) return absPath;
    const normAbs = absPath.replace(/\\/g, '/').toLowerCase();
    const normWs = wsDir.replace(/\\/g, '/').toLowerCase().replace(/\/+$/, '');
    if (normAbs === normWs) return '.';
    if (normAbs.startsWith(normWs + '/')) {
        return absPath.slice(wsDir.length).replace(/\\/g, '/').replace(/^\/+/, '');
    }
    return absPath;
}

// 从文件菜单选择文件 → 加入输入区附件 chip（与 Ctrl+V/预览选择同一套逻辑）
// 菜单只列工作区文件（相对路径）；读取权限由后端裁决
function attachFilePath(filePath) {
    const rel = filePathToInsert(filePath);
    if (!rel || rel === '.') return;
    if (pendingAttachments.some(a => a.path === rel)) {
        _closeAttachMenu();
        return;
    }
    pendingAttachments.push({
        path: rel,
        name: rel.split(/[\\/]/).pop(),
        media_type: '',
    });
    renderComposerAttachments();
    updateComposerButtons();
    _closeAttachMenu();
}

// ── 技能菜单：工作区 + 内置技能（显示中文名，点击加入输入区）──

let _attachSkills = [];
let _attachSkillsSeq = 0;

async function _loadAttachSkills() {
    const listEl = document.getElementById('attach-skills-list');
    if (!listEl || !currentWorkspace) return;
    const seq = ++_attachSkillsSeq;
    listEl.innerHTML = '<div class="attach-menu-empty">加载中...</div>';
    try {
        const resp = await fetch(`/api/skills?workspace=${encodeURIComponent(currentWorkspace.uuid)}`);
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();
        if (seq !== _attachSkillsSeq) return;
        _attachSkills = data.skills || [];
        const input = _attachMenuEl && _attachMenuEl.querySelector('.attach-menu-search[data-search="skills"]');
        _filterAttachSkills(input ? input.value : '');
    } catch (err) {
        if (seq !== _attachSkillsSeq) return;
        listEl.innerHTML = `<div class="attach-menu-error">加载失败: ${escapeHtml(err.message)}</div>`;
    }
}

function _filterAttachSkills(query) {
    const listEl = document.getElementById('attach-skills-list');
    if (!listEl) return;
    const q = (query || '').trim().toLowerCase();
    const skills = _attachSkills.filter(s => {
        // 只列 web 主会话（master 角色 / web 接口）能读取的技能，避免模型 read 失败
        const roles = s.roles || [];
        if (roles.length && !roles.includes('master')) return false;
        const interfaces = s.interfaces || [];
        if (interfaces.length && !interfaces.includes('web')) return false;
        if (!q) return true;
        return [s.name, s.id, s.description].some(v => String(v || '').toLowerCase().includes(q));
    });
    listEl.innerHTML = '';
    if (skills.length === 0) {
        listEl.innerHTML = '<div class="attach-menu-empty">未找到匹配技能</div>';
        return;
    }
    for (const skill of skills) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'attach-menu-item attach-menu-skill';
        btn.title = skill.description || skill.id;
        const nameEl = document.createElement('span');
        nameEl.className = 'attach-item-name';
        nameEl.textContent = skill.name || skill.id;
        btn.appendChild(nameEl);
        if (skill.name && skill.name !== skill.id) {
            const idEl = document.createElement('span');
            idEl.className = 'attach-item-path';
            idEl.textContent = skill.id;
            btn.appendChild(idEl);
        }
        btn.addEventListener('click', () => _attachSkill(skill));
        listEl.appendChild(btn);
    }
}

function _attachSkill(skill) {
    const id = skill.id;
    if (!id) return;
    const name = skill.name || id;
    if (!pendingAttachments.some(a => a.skill === id)) {
        pendingAttachments.push({
            skill: id,
            name: name,
            label: `技能：${name}`,
        });
    }
    renderComposerAttachments();
    updateComposerButtons();
    _closeAttachMenu();
}
