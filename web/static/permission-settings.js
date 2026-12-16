// ── 工作区权限设置：预设、规则与高级设置 ──
// 依赖 app.js 的 currentWorkspace、utils.js 的 escapeHtml。

let permState = {
    workspace: '',
    preset: 'standard',
    policy: {},
    additionalDirectories: [],
    presets: [],
    rules: [],
    builtinRules: [],
    filter: 'all',
};

const PERM_DECISION_LABELS = {allow: '允许', deny: '禁止', ask: '询问'};

function permWsUuid() {
    return (typeof currentWorkspace !== 'undefined' && currentWorkspace)
        ? (currentWorkspace.uuid || '') : '';
}

function permApiBase() {
    return `/api/workspaces/${encodeURIComponent(permState.workspace)}/permission`;
}

function setPermStatus(text, isError) {
    const el = document.getElementById('perm-status');
    if (!el) return;
    el.textContent = text || '';
    el.className = 'settings-status' + (isError ? ' error' : '');
}

function permPoliciesEqual(a, b) {
    if (!a || !b) return false;
    const oa = a.outside || {};
    const ob = b.outside || {};
    return !!a.enabled === !!b.enabled
        && (a.default_mode || '') === (b.default_mode || '')
        && !!a.readonly_bypass === !!b.readonly_bypass
        && !!a.judge_enabled === !!b.judge_enabled
        && (oa.read || '') === (ob.read || '')
        && (oa.write || '') === (ob.write || '')
        && (oa.delete || '') === (ob.delete || '')
        && (oa.navigate || '') === (ob.navigate || '');
}

async function loadWorkspacePermissions() {
    const uuid = permWsUuid();
    if (!uuid) return;
    permState.workspace = uuid;
    setPermStatus('加载中...');
    try {
        const filter = document.getElementById('perm-decision-filter')?.value || 'all';
        permState.filter = filter;
        const [cfgResp, rulesResp] = await Promise.all([
            fetch(permApiBase()),
            fetch(`${permApiBase()}/rules?decision=${encodeURIComponent(filter)}`),
        ]);
        const cfgData = await cfgResp.json().catch(() => ({}));
        if (!cfgResp.ok) throw new Error(cfgData.detail || '权限配置加载失败');
        const rulesData = await rulesResp.json().catch(() => ({}));
        if (!rulesResp.ok) throw new Error(rulesData.detail || '规则加载失败');
        permState.preset = cfgData.preset || 'standard';
        permState.policy = cfgData.policy || {};
        permState.additionalDirectories = cfgData.additional_directories || [];
        permState.presets = cfgData.presets || [];
        permState.rules = rulesData.rules || [];
        permState.builtinRules = rulesData.builtin_rules || [];
        renderPermPresets();
        renderPermAdvanced();
        fillPermDirs();
        renderPermRules();
        setPermStatus('');
    } catch (e) {
        setPermStatus('加载失败: ' + e.message, true);
    }
}

function renderPermPresets() {
    const root = document.getElementById('perm-preset-list');
    if (!root) return;
    const badge = document.getElementById('perm-custom-badge');
    if (badge) badge.hidden = permState.preset !== 'custom';
    const items = (permState.presets || []).map(p => {
        const checked = permState.preset === p.name;
        return `<label class="perm-preset-item${checked ? ' active' : ''}">
            <input type="radio" name="perm-preset" value="${escapeHtml(p.name)}"${checked ? ' checked' : ''}>
            <span class="perm-preset-title">${escapeHtml(p.label || p.name)}</span>
            <span class="perm-preset-desc">${escapeHtml(p.description || '')}</span>
        </label>`;
    }).join('');
    const custom = permState.preset === 'custom'
        ? `<div class="perm-preset-item active">
            <span class="perm-preset-title">自定义</span>
            <span class="perm-preset-desc">当前策略由高级设置改动而来；选择上方任一预设可恢复。</span>
        </div>`
        : '';
    root.innerHTML = items + custom;
    root.querySelectorAll('input[name="perm-preset"]').forEach(input => {
        input.addEventListener('change', () => savePermPreset(input.value));
    });
}

function fillPermDirs() {
    const el = document.getElementById('perm-additional-dirs');
    if (el) el.value = (permState.additionalDirectories || []).join('\n');
}

function renderPermAdvanced() {
    const p = permState.policy || {};
    const outside = p.outside || {};
    const setValue = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.value = value == null ? '' : value;
    };
    setValue('perm-outside-read', outside.read || 'allow');
    setValue('perm-outside-write', outside.write || 'ask');
    setValue('perm-outside-delete', outside.delete || 'ask');
    setValue('perm-outside-navigate', outside.navigate || 'allow');
    const ro = document.getElementById('perm-readonly-bypass');
    if (ro) ro.checked = p.readonly_bypass !== false;
    const judge = document.getElementById('perm-judge-enabled');
    if (judge) judge.checked = p.judge_enabled !== false;
}

async function putWorkspacePermission(body, okMsg) {
    if (!permState.workspace) return false;
    setPermStatus('保存中...');
    try {
        const resp = await fetch(permApiBase(), {
            method: 'PUT',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) throw new Error(data.detail || '保存失败');
        await loadWorkspacePermissions();
        setPermStatus(okMsg || '✓ 已保存');
        return true;
    } catch (e) {
        setPermStatus('✗ ' + e.message, true);
        return false;
    }
}

async function savePermPreset(name) {
    const preset = (permState.presets || []).find(p => p.name === name);
    await putWorkspacePermission(
        {preset: name},
        `✓ 已切换为「${preset ? (preset.label || preset.name) : name}」`,
    );
}

async function savePermDirs() {
    const dirs = (document.getElementById('perm-additional-dirs')?.value || '')
        .split('\n').map(s => s.trim()).filter(Boolean);
    const body = {preset: permState.preset, additional_directories: dirs};
    if (permState.preset === 'custom') body.policy = permState.policy;
    await putWorkspacePermission(body, '✓ 目录已保存');
}

async function savePermAdvanced() {
    const base = permState.policy || {};
    const policy = {
        enabled: base.enabled !== false,
        default_mode: base.default_mode || 'ai',
        outside: {
            read: document.getElementById('perm-outside-read')?.value || 'allow',
            write: document.getElementById('perm-outside-write')?.value || 'ask',
            delete: document.getElementById('perm-outside-delete')?.value || 'ask',
            navigate: document.getElementById('perm-outside-navigate')?.value || 'allow',
        },
        readonly_bypass: !!document.getElementById('perm-readonly-bypass')?.checked,
        judge_enabled: !!document.getElementById('perm-judge-enabled')?.checked,
    };
    const matched = (permState.presets || []).find(p => permPoliciesEqual(p.policy, policy));
    const body = {preset: matched ? matched.name : 'custom'};
    if (!matched) body.policy = policy;
    await putWorkspacePermission(
        body,
        matched ? `✓ 已恢复为「${matched.label || matched.name}」` : '✓ 已保存为自定义策略',
    );
}

function permRuleSentence(rule) {
    const match = rule.match || {};
    const value = Array.isArray(match.value) ? match.value.join(' ') : (match.value || '');
    const kind = rule.kind || 'command';
    const type = match.type || '';
    if (kind === 'command') {
        if (type === 'exact') return `运行命令「${value}」`;
        if (type === 'prefix') return `运行以「${value}」开头的命令`;
        return `运行命令 ${value}`;
    }
    if (kind === 'browser:navigate') {
        return type === 'prefix' ? `打开以 ${value} 开头的网址` : `打开网址 ${value}`;
    }
    const op = { 'path:read': '读取', 'path:write': '写入', 'path:delete': '删除' }[kind] || kind;
    if (type === 'prefix') return `${op}以 ${value} 开头的路径`;
    if (type === 'glob') return `${op}路径 ${value}`;
    return `${op}路径 ${value}`;
}

function permRuleSource(rule) {
    if (rule.granted_by === 'judge' || rule.source === 'judge') return 'AI 添加';
    if (rule.granted_by === 'user' || rule.source === 'granted') return '你记住的';
    return '手动添加';
}

function renderPermRules() {
    const root = document.getElementById('perm-rules-list');
    if (!root) return;
    const rules = permState.rules || [];
    const builtin = permState.builtinRules || [];
    let html = '';
    if (!rules.length) {
        html += '<div class="form-hint">暂无规则</div>';
    } else {
        const rows = rules.map(rule => {
            const decision = PERM_DECISION_LABELS[rule.decision] || rule.decision;
            const cls = rule.decision === 'allow' ? 'chip chip-ok'
                : rule.decision === 'deny' ? 'chip chip-deny' : 'chip chip-ask';
            const enabled = rule.enabled !== false;
            return `<tr>
                <td><span class="${cls}">${escapeHtml(decision)}</span></td>
                <td>${escapeHtml(permRuleSentence(rule))}</td>
                <td>${escapeHtml(permRuleSource(rule))}${enabled ? '' : '（停用）'}</td>
                <td>${escapeHtml(String(rule.hits || 0))}</td>
                <td>
                    <button class="btn-ghost" data-perm-toggle="${escapeHtml(rule.id)}" data-enabled="${enabled ? '0' : '1'}">${enabled ? '停用' : '启用'}</button>
                    <button class="icon-btn danger" title="删除规则" data-perm-delete="${escapeHtml(rule.id)}">${MS_ICONS.trash}</button>
                </td>
            </tr>`;
        }).join('');
        html += `<table class="settings-table perm-rules-table" style="margin-top:8px;">
            <colgroup>
                <col class="perm-col-decision">
                <col>
                <col class="perm-col-source">
                <col class="perm-col-hits">
                <col class="perm-col-ops">
            </colgroup>
            <thead><tr><th>处理</th><th>规则</th><th>来源</th><th>命中</th><th>操作</th></tr></thead>
            <tbody>${rows}</tbody>
        </table>`;
    }
    if (builtin.length) {
        const items = builtin.map(r => `<li>${escapeHtml(r.note || r.display || (r.match && r.match.value) || '')}</li>`).join('');
        html += `<details style="margin-top:10px;"><summary class="hint">内置保护规则（只读）</summary><ul class="hint">${items}</ul></details>`;
    }
    root.innerHTML = html;
    root.querySelectorAll('[data-perm-toggle]').forEach(btn => {
        btn.addEventListener('click', () => togglePermRule(btn.dataset.permToggle, btn.dataset.enabled === '1'));
    });
    root.querySelectorAll('[data-perm-delete]').forEach(btn => {
        btn.addEventListener('click', () => deletePermRule(btn.dataset.permDelete));
    });
}

async function togglePermRule(ruleId, enabled) {
    try {
        const resp = await fetch(`${permApiBase()}/rules/${encodeURIComponent(ruleId)}`, {
            method: 'PATCH',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({enabled}),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) throw new Error(data.detail || '更新失败');
        await loadWorkspacePermissions();
        setPermStatus(enabled ? '✓ 已启用' : '✓ 已停用');
    } catch (e) {
        setPermStatus('✗ ' + e.message, true);
    }
}

async function deletePermRule(ruleId) {
    if (!confirm('确定删除这条规则？')) return;
    try {
        const resp = await fetch(`${permApiBase()}/rules/${encodeURIComponent(ruleId)}`, {method: 'DELETE'});
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) throw new Error(data.detail || '删除失败');
        await loadWorkspacePermissions();
        setPermStatus('✓ 已删除');
    } catch (e) {
        setPermStatus('✗ ' + e.message, true);
    }
}

async function createPermRule() {
    const value = (document.getElementById('perm-rule-value')?.value || '').trim();
    if (!value) {
        setPermStatus('✗ 请先填写规则内容', true);
        return;
    }
    const body = {
        decision: document.getElementById('perm-rule-decision')?.value || 'allow',
        target: document.getElementById('perm-rule-target')?.value || 'command',
        value,
        prefix: !!document.getElementById('perm-rule-prefix')?.checked,
        note: (document.getElementById('perm-rule-note')?.value || '').trim(),
    };
    try {
        const resp = await fetch(`${permApiBase()}/rules`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) throw new Error(data.detail || '添加失败');
        const valEl = document.getElementById('perm-rule-value');
        const noteEl = document.getElementById('perm-rule-note');
        if (valEl) valEl.value = '';
        if (noteEl) noteEl.value = '';
        await loadWorkspacePermissions();
        setPermStatus('✓ 规则已添加');
    } catch (e) {
        setPermStatus('✗ ' + e.message, true);
    }
}

async function clearPermRules() {
    if (!confirm('清除当前工作区的所有规则？手动添加和记住的规则也会一起清掉，内置保护规则不受影响。')) return;
    try {
        const resp = await fetch(`${permApiBase()}/rules/clear`, {method: 'POST'});
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) throw new Error(data.detail || '清除失败');
        await loadWorkspacePermissions();
        setPermStatus(`✓ 已清除 ${data.removed || 0} 条`);
    } catch (e) {
        setPermStatus('✗ ' + e.message, true);
    }
}

(function initPermissionsSettings() {
    document.addEventListener('DOMContentLoaded', () => {
        const bind = (id, fn) => {
            const el = document.getElementById(id);
            if (el) el.addEventListener('click', fn);
        };
        bind('perm-add-rule-btn', createPermRule);
        bind('perm-clear-rules-btn', clearPermRules);
        bind('perm-save-dirs-btn', savePermDirs);
        bind('perm-save-advanced-btn', savePermAdvanced);
        const filter = document.getElementById('perm-decision-filter');
        if (filter) filter.addEventListener('change', loadWorkspacePermissions);
    });
})();
