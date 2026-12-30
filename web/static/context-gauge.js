// ── 输入区上下文占用指示器（Context Gauge）────────────────────────────
// 设计：workspace/default/cili-context-gauge-plan-2026-11-13.md
// 胶囊按钮显示「当前消息体 token / 模型窗口」占比；点击展开当前会话信息面板。
// 数据口径与自动压缩一致（core/compression.py count_messages_tokens）。
//
// 依赖 app.js 的全局：currentWorkspace / currentSession / sessionRunning / isSending /
// openAnchoredMenu；utils.js 的 escapeHtml / showToast。
//
// 整文件包在 IIFE 里：文件内的 open()/close() 若是全局函数声明，会覆盖同名的
// window.open / window.close（经典 script 的顶层函数即 window 属性），
// 导致其它脚本里的 window.open（分享会话等）被顶掉。

(function () {

let _ctxInitialized = false;
let _ctxSeq = 0;        // 丢弃过期响应
let _ctxReport = null;  // 最近一次成功响应
let _ctxReportKey = ''; // 该响应所属会话
let _ctxPopover = null; // 打开中的面板
let _ctxUnavailable = false;

let _ctxBtn = null;
let _ctxPct = null;
let _ctxBar = null;

function _ctxSessionKey() {
    return currentWorkspace && currentSession
        ? sessionKeyOf(currentWorkspace.uuid, currentSession.session_id)
        : '';
}

function _fmtInt(n) {
    return (Number(n) || 0).toLocaleString();
}

function _fmtPct(v) {
    return `${Math.round((Number(v) || 0) * 100)}%`;
}

function _fmtBytes(n) {
    n = Number(n) || 0;
    if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)} MB`;
    if (n >= 1_000) return `${(n / 1_000).toFixed(1)} KB`;
    return `${n} B`;
}

function _fmtSpeed(v) {
    return `${Math.round(Number(v) || 0).toLocaleString()} t/s`;
}

// ── 数据获取 ──────────────────────────────────────────────────────────

async function refresh() {
    const key = _ctxSessionKey();
    if (!key) {
        _hideGauge();
        close();
        return;
    }
    const seq = ++_ctxSeq;
    try {
        const resp = await fetch(
            `/api/workspaces/${currentWorkspace.uuid}/sessions/${currentSession.session_id}/context`
        );
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();
        if (seq !== _ctxSeq || key !== _ctxSessionKey()) return; // 已切会话/已有新请求
        _ctxReport = data;
        _ctxReportKey = key;
        _ctxUnavailable = false;
        _renderGauge(data);
        if (_ctxPopover) _renderPopover(data);
    } catch (e) {
        if (seq !== _ctxSeq || key !== _ctxSessionKey()) return;
        _paintUnavailable(key);
    }
}

// 服务端 SSE 推送的最新快照（session_context 事件；运行中由后端定时推送）
function applyReport(sessionId, data) {
    if (!currentSession || currentSession.session_id !== sessionId) return;
    const key = _ctxSessionKey();
    if (!key || !data) return;
    ++_ctxSeq; // 作废在途 REST 响应，避免旧快照覆盖推送值
    _ctxReport = data;
    _ctxReportKey = key;
    _ctxUnavailable = false;
    _renderGauge(data);
    if (_ctxPopover) _renderPopover(data);
}

function _paintUnavailable(key) {
    _ctxUnavailable = true;
    if (_ctxReportKey !== key) {
        // 从未成功过：显示占位，保留旧会话的数值不串台
        _ctxReport = null;
        _ctxBtn.hidden = false;
        _ctxBtn.removeAttribute('data-level');
        _ctxPct.textContent = '—';
        _ctxBar.style.strokeDashoffset = '100';
        _ctxBtn.title = '上下文获取失败';
        _ctxBtn.setAttribute('aria-label', '上下文获取失败');
        if (_ctxPopover) _renderPopover(null);
    }
}

function _hideGauge() {
    if (!_ctxBtn) return;
    _ctxBtn.hidden = true;
    _ctxBtn.removeAttribute('data-level');
    _ctxPct.textContent = '—';
    _ctxBar.style.strokeDashoffset = '100';
    _ctxBtn.title = '上下文占用';
    _ctxBtn.setAttribute('aria-label', '上下文占用');
}

// ── 胶囊渲染 ──────────────────────────────────────────────────────────

// 与后端阈值线同步：警告线 / 自动压缩线（无阈值数据时保持普通态）
function _ctxLevel(data) {
    const ratio = Number(data.ratio) || 0;
    const compactRatio = Number(data.compact_threshold_ratio) || 0;
    const warnRatio = Number(data.warn_threshold_ratio) || 0;
    if (compactRatio > 0 && ratio >= compactRatio) return 'danger';
    if (warnRatio > 0 && ratio >= warnRatio) return 'warn';
    return 'normal';
}

function _ctxUsedTokens(data) {
    if (data.used_tokens != null) return Number(data.used_tokens) || 0;
    const last = data.last_request || null;
    if (last) return Number(last.total_tokens) || 0;
    if (data.total_context_tokens != null) return Number(data.total_context_tokens) || 0;
    return Number(data.context_tokens) || 0;
}

function _renderGauge(data) {
    const ratio = Number(data.ratio) || 0;
    const pct = Math.round(ratio * 100);
    const maxTokens = Number(data.max_context_tokens) || 0;
    const tokens = _ctxUsedTokens(data);

    _ctxBtn.hidden = false;
    const level = _ctxLevel(data);
    if (level === 'normal') {
        _ctxBtn.removeAttribute('data-level');
    } else {
        _ctxBtn.dataset.level = level;
    }

    const ringPct = Math.max(0, Math.min(100, pct));
    _ctxBar.style.strokeDashoffset = String(100 - ringPct);
    _ctxPct.textContent = pct < 1 && tokens > 0 ? '<1%' : `${pct}%`;

    const last = data.last_request || null;
    const staleNote = data.stale ? '（已压缩，下一轮请求后更新）' : '';
    const switchNote = last && last.note ? `（${last.note}）` : '';
    const label = maxTokens > 0
        ? `上下文占用 ${pct}%（${_fmtInt(tokens)} / ${_fmtInt(maxTokens)} tokens）${staleNote}${switchNote}`
        : '上下文占用（上下文预算未配置）';
    _ctxBtn.title = label;
    _ctxBtn.setAttribute('aria-label', label);
}

// ── 面板渲染 ──────────────────────────────────────────────────────────

function _row(key, value, extraHtml = '') {
    return `<div class="ctx-row"><span class="ctx-key">${escapeHtml(key)}</span>`
        + `<span class="ctx-val">${value}${extraHtml}</span></div>`;
}

function _renderPopover(data) {
    if (!_ctxPopover) return;
    if (!data) {
        _ctxPopover.innerHTML = '<div class="ctx-loading">加载中…</div>';
        return;
    }

    const ratio = Number(data.ratio) || 0;
    const pct = Math.round(ratio * 100);
    const messageTokens = Number(data.context_tokens) || 0;
    const last = data.last_request || null;
    const tokens = _ctxUsedTokens(data);
    const maxTokens = Number(data.max_context_tokens) || 0;
    const usage = data.usage || {};
    const sess = data.session || {};
    const model = data.model || {};
    const level = _ctxLevel(data);
    const barWidth = Math.max(0, Math.min(100, pct));
    const thresholdPct = Math.round((Number(data.compact_threshold_ratio) || 0) * 100);
    const thresholdTokens = Number(data.compact_threshold_tokens) || 0;
    const warnTokens = Number(data.warn_threshold_tokens) || 0;
    const warnPct = Math.round((Number(data.warn_threshold_ratio) || 0) * 100);
    const overCompact = maxTokens > 0 && thresholdTokens > 0 && tokens >= thresholdTokens;
    const overWarn = maxTokens > 0 && warnTokens > 0 && tokens >= warnTokens;

    const sourceTag = !last && data.estimated
        ? '<span class="ctx-tag">存盘估算</span>' : '';
    const modelLabel = escapeHtml(model.name || '—')
        + (model.protocol ? ` · ${escapeHtml(model.protocol)}` : '');
    const thresholdLabel = thresholdTokens > 0
        ? ` · 自动压缩阈值 ${thresholdPct}%（${_fmtInt(thresholdTokens)} tokens）`
        : '';

    // 仅在多模型时展示分桶明细（单模型已在上方「模型」行体现）
    const buckets = Object.entries(usage.models || {}).filter(([, b]) => b && typeof b === 'object');
    const breakdown = buckets.length > 1
        ? '<div class="ctx-model-title">按模型</div>'
            + buckets.slice(0, 5).map(([name, b]) => (
                `<div class="ctx-model"><span class="ctx-model-name">${escapeHtml(name)}</span>`
                + `${_fmtInt(b.api_calls)} 次 · 输入 ${_fmtInt(b.input_tokens)} / 输出 ${_fmtInt(b.output_tokens)}</div>`
            )).join('')
            + (buckets.length > 5 ? `<div class="ctx-model">等 ${buckets.length} 个模型</div>` : '')
        : '';
    const msgBreakdown = Number(sess.subagent_message_count) > 0
        ? `（主 ${_fmtInt(sess.main_message_count)} + 子代理 ${_fmtInt(sess.subagent_message_count)}）`
        : '';

    const warning = overCompact
        ? `<div class="ctx-warning">已达自动压缩线（${thresholdPct}%）：下一次请求前将压缩早期历史</div>`
        : (overWarn
            ? `<div class="ctx-warning">已达警告线（${warnPct}%）：即将自动压缩历史，请保存关键状态</div>`
            : '');

    _ctxPopover.innerHTML = `
        <div class="ctx-head">
            <span class="ctx-title">上下文占用</span>
            <span class="ctx-pct" data-level="${level}">${pct}%</span>
        </div>
        <div class="ctx-bar" data-level="${level}">
            <div class="ctx-bar-fill" style="width:${barWidth}%"></div>
            <div class="ctx-bar-mark" style="left:${Math.min(100, thresholdPct)}%" title="自动压缩阈值 ${thresholdPct}%（${_fmtInt(thresholdTokens)} tokens）"></div>
        </div>
        <div class="ctx-bar-meta">
            已用 ${_fmtInt(tokens)} / ${_fmtInt(maxTokens)} tokens · 剩余 ${_fmtInt(data.remaining_tokens)}${thresholdLabel}
            ${data.stale ? ' · 已压缩，下一轮请求后更新' : ''}
            ${last && last.note ? ` · ${escapeHtml(last.note)}` : ''}
        </div>
        <div class="ctx-model-line">
            <span class="ctx-key">模型</span>
            <span class="ctx-model-val">${modelLabel}</span>
            ${sourceTag}
        </div>
        ${warning}
        <div class="ctx-grid">
            <div class="ctx-col">
                <div class="ctx-section-title">上下文构成（tokens）</div>
                <div class="ctx-section">
                    ${_row('消息历史', _fmtInt(messageTokens))}
                    ${_row('系统提示词', data.system_prompt_tokens == null
                        ? '—（下一轮后统计）' : `≈ ${_fmtInt(data.system_prompt_tokens)}`)}
                    ${_row('工具定义', data.tool_schema_tokens == null
                        ? '—（下一轮后统计）' : `≈ ${_fmtInt(data.tool_schema_tokens)}`)}
                    ${_row('合计', data.total_context_tokens == null
                        ? '—' : `≈ ${_fmtInt(data.total_context_tokens)}`)}
                    ${_row('请求体大小', _fmtBytes(data.body_size))}
                </div>
            </div>
            <div class="ctx-col">
                <div class="ctx-section-title">会话</div>
                <div class="ctx-section">
                    ${_row('会话 ID', escapeHtml(data.session_id || ''),
                        '<button class="ctx-copy" type="button" data-copy-session '
                        + 'title="复制会话 ID" aria-label="复制会话 ID">⧉</button>')}
                    ${_row('消息', `${_fmtInt(sess.message_count)} 条${msgBreakdown} · 用户 ${_fmtInt(sess.user_turn_count)} 轮`)}
                    ${_row('创建', escapeHtml(sess.created_at || '未知'))}
                    ${_row('更新', escapeHtml(sess.updated_at || '未知'))}
                </div>
                <div class="ctx-section-title">累计用量</div>
                <div class="ctx-section">
                    ${_row('API 调用', `${_fmtInt(usage.api_calls)} 次`)}
                    ${_row('输入 / 输出', `${_fmtInt(usage.input_tokens)} / ${_fmtInt(usage.output_tokens)}`)}
                    ${_row('缓存读 / 写', `${_fmtInt(usage.cache_read_tokens)} / ${_fmtInt(usage.cache_creation_tokens)}`)}
                    ${_row('缓存命中率', _fmtPct(usage.cache_hit_ratio))}
                    ${_row('速度', `预填充 ${_fmtSpeed(usage.prefill_speed)} · 生成 ${_fmtSpeed(usage.generation_speed)}`)}
                    ${breakdown}
                </div>
            </div>
        </div>
        `;
}

// ── 面板开关 ──────────────────────────────────────────────────────────

function _isOpen() {
    return !!_ctxPopover;
}

function open() {
    if (_ctxPopover || !_ctxBtn) return;
    _ctxPopover = document.createElement('div');
    _ctxPopover.className = 'context-popover';
    const report = (!_ctxUnavailable && _ctxReportKey === _ctxSessionKey())
        ? _ctxReport : null;
    _renderPopover(report);
    _ctxPopover.addEventListener('click', _onPopoverClick);
    openAnchoredMenu(_ctxPopover, _ctxBtn, true);
    _ctxBtn.setAttribute('aria-expanded', 'true');
    refresh(); // 打开即刷新
}

function close() {
    if (!_ctxPopover) return;
    _ctxPopover.remove();
    _ctxPopover = null;
    if (_ctxBtn) _ctxBtn.setAttribute('aria-expanded', 'false');
}

function _toggle(e) {
    e.stopPropagation();
    if (_ctxPopover) close();
    else open();
}

function _onPopoverClick(e) {
    const copyBtn = e.target.closest('[data-copy-session]');
    if (!copyBtn) return;
    e.stopPropagation();
    _copySessionId();
}

function _onDocumentClick(e) {
    if (!_ctxPopover) return;
    if (_ctxBtn && _ctxBtn.contains(e.target)) return; // 按钮点击由 _toggle 处理
    if (_ctxPopover.contains(e.target)) return;
    close();
}

function _onKeydown(e) {
    if (e.key === 'Escape') close();
}

function _onScroll(e) {
    // 面板内部滚动不关闭；其余页面滚动关闭（与侧栏菜单一致）
    if (_ctxPopover && e.target instanceof Node && _ctxPopover.contains(e.target)) return;
    close();
}

// ── 复制会话 ID ───────────────────────────────────────────────────────

function _copySessionId() {
    const text = (currentSession && currentSession.session_id)
        || (_ctxReport && _ctxReport.session_id) || '';
    if (!text) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(
            () => showToast('已复制'),
            () => showToast('复制失败')
        );
        return;
    }
    // 非安全上下文降级（与 file-tree.js 复制路径同一写法）
    const area = document.createElement('textarea');
    area.value = text;
    document.body.appendChild(area);
    area.select();
    try {
        document.execCommand('copy');
        showToast('已复制');
    } catch (e) {
        showToast('复制失败');
    }
    area.remove();
}

// ── 初始化 ────────────────────────────────────────────────────────────

function init() {
    if (_ctxInitialized) return;
    _ctxInitialized = true;
    _ctxBtn = document.getElementById('context-gauge-btn');
    if (!_ctxBtn) return;
    _ctxPct = _ctxBtn.querySelector('.context-gauge-pct');
    _ctxBar = _ctxBtn.querySelector('.ring-bar');

    _ctxBtn.addEventListener('click', _toggle);
    document.addEventListener('click', _onDocumentClick);
    document.addEventListener('keydown', _onKeydown);
    window.addEventListener('resize', close);
    window.addEventListener('scroll', _onScroll, true);
    // 运行中的增长由服务端 SSE 推送；回合收尾再补一次快照兜底极短回合
    window.addEventListener('cili:turn-complete', () => refresh());
}

window.ContextGauge = { init, refresh, applyReport, close, isOpen: _isOpen };

})();
