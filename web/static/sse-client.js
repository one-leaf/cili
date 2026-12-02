// ── sse-client.js ── 全局 SSE 事件流客户端（master 工具流 + 子代理事件路由）
// 子代理卡片的全部状态与渲染由 agent-cards.js 的 AgentCardStore 负责。
// 依赖 app.js: currentWorkspace, currentSession, chatMessages, loadSession,
//   setQueueState, handleDeliveredBatch, addMessage, foregroundStreamSessionId,
//   isSending, isStopping, updateComposerButtons
// 依赖 utils.js: renderMarkdownWithLinks
// 依赖 chat.js: toolStreamTimers, activeTurnContainers

// ── 全局状态 ──
let _eventSource = null;          // 当前 EventSource
let _esWasDisconnected = false;   // 曾断线（onopen 时用于对齐）
let _lastHidden = document.hidden;  // 上次可见性：重复派发/加载期事件据此短路

// master 自动恢复流式渲染（后台 agent 完成后 master 继续执行，text 逐 token 推送）
let _masterResumeOpenBlock = null;
const _resumeAgentSpawnCalls = new Set(); // {kind:'text'|'thinking', text, el}

// ── 事件流生命周期 ──

function connectEventSource() {
    closeEventSource();
    if (!currentWorkspace || !currentSession) return;
    const params = new URLSearchParams({
        workspace_uuid: currentWorkspace.uuid,
        session_id: currentSession.session_id,
        // 跨会话的工作区级变更不受 session 过滤：服务端据此放行
        types: 'workflow_changed,session_changed,files_changed,inbox_changed',
    });
    const token = getAccessToken();
    if (token) params.set('token', token);

    const es = new EventSource(`/api/events?${params.toString()}`);
    es.onmessage = (ev) => {
        try {
            handleBusEvent(JSON.parse(ev.data));
        } catch (e) {
            console.error('解析事件流失败:', e);
        }
    };
    es.onopen = () => {
        if (_esWasDisconnected) {
            _esWasDisconnected = false;
            alignAfterReconnect();
            // 断线重连常发生在升级重启之后：版本变了立即刷新，不必等定时检查
            if (typeof reloadIfUpgraded === 'function') reloadIfUpgraded();
        }
    };
    es.onerror = () => { _esWasDisconnected = true; };
    _eventSource = es;
}

function closeEventSource(markDisconnected = false) {
    const had = _eventSource !== null;
    if (_eventSource) {
        _eventSource.close();
        _eventSource = null;
    }
    _esWasDisconnected = markDisconnected && had;
}

// 标签页切到后台时断开事件流，回前台重连并按「刷新恢复」的路径自愈。
document.addEventListener('visibilitychange', () => {
    if (document.hidden === _lastHidden) return;
    _lastHidden = document.hidden;
    if (document.hidden) {
        closeEventSource(true);
        return;
    }
    connectEventSource();
    if (currentSession && foregroundStreamSessionId !== currentSession.session_id) {
        loadSession(currentSession.session_id);
    }
});

// 重连对齐：展开中的 running 卡片补拉详情 + master 工具流按 offset 补拉
async function alignAfterReconnect() {
    if (window.AgentCardStore) {
        await AgentCardStore.alignAfterReconnect();
    }
    await syncMasterToolStreams();
}

// ── 主路由 ──

let _loadSessionsTimer = null;
function scheduleLoadSessions() {
    clearTimeout(_loadSessionsTimer);
    _loadSessionsTimer = setTimeout(() => {
        if (typeof loadSessions === 'function') loadSessions();
    }, 300);
}

let _workflowRefreshTimer = null;
function scheduleWorkflowRefresh() {
    clearTimeout(_workflowRefreshTimer);
    _workflowRefreshTimer = setTimeout(() => {
        if (window.WorkflowPane && typeof WorkflowPane.refresh === 'function') {
            WorkflowPane.refresh();
        }
    }, 300);
}

// 文件变更节流：工具循环里 files_changed 可能连续到达，纯防抖会被饿死。
let _filesChangedTimer = null;
let _filesChangedLast = 0;
const FILES_CHANGED_MIN_MS = 1000;
function scheduleFilesChanged() {
    const wait = Math.max(0, FILES_CHANGED_MIN_MS - (Date.now() - _filesChangedLast));
    if (wait === 0) {
        _filesChangedLast = Date.now();
        window.dispatchEvent(new CustomEvent('cili:files-changed'));
        return;
    }
    if (_filesChangedTimer) return;
    _filesChangedTimer = setTimeout(() => {
        _filesChangedTimer = null;
        _filesChangedLast = Date.now();
        window.dispatchEvent(new CustomEvent('cili:files-changed'));
    }, wait);
}

// 子代理开始/结束、回合收尾后，后台计数可能变化；以 /status 快照为准刷新黄态。
let _activityRefreshTimer = null;
function scheduleActivityRefresh() {
    clearTimeout(_activityRefreshTimer);
    _activityRefreshTimer = setTimeout(() => {
        if (typeof refreshSessionStatus === 'function' && currentSession) {
            refreshSessionStatus(currentSession.session_id);
        }
    }, 250);
}

function handleBusEvent(e) {
    // workflow_agent 的工具结果由子代理信息条表示（历史同样如此），不再渲染普通工具结果气泡
    if (e.type === 'tool_result' && e.tool === 'workflow_agent') return;
    if (!e || typeof e !== 'object') return;

    // 工作区级变更：与当前会话无关（后台子代理/工作流/其他接入端），
    // 必须在会话过滤之前处理，否则永远收不到。
    if (e.type === 'inbox_changed') {
        if (window.Inbox) Inbox.onBusEvent(e);
        return;
    }
    if (e.type === 'workflow_changed') {
        scheduleWorkflowRefresh();
        // 面板会话可能被重命名/新建，侧栏会话列表一并刷新
        scheduleLoadSessions();
        if (window.WorkflowPane && WorkflowPane.onBusEvent) WorkflowPane.onBusEvent(e);
        return;
    }
    if (e.type === 'workflow_run_announcement') {
        // 运行开始时后端往会话里插了一条 user 消息，重拉当前会话显示它
        if (window.WorkflowPane && WorkflowPane.onBusEvent) WorkflowPane.onBusEvent(e);
        return;
    }
    if (e.type === 'session_changed') {
        scheduleLoadSessions();
        return;
    }
    if (e.type === 'files_changed') {
        scheduleFilesChanged();
        return;
    }

    if (!currentSession || e.session_id !== currentSession.session_id) return;

    // 队列事件必须在任何去重早退之前处理：队列条是服务端权威状态。
    if (e.type === 'queue_update') {
        setQueueState(e.items, e.paused, e.reason);
        return;
    }
    if (e.type === 'user_message') {
        const fresh = handleDeliveredBatch(e);
        if (foregroundStreamSessionId !== currentSession.session_id && fresh && e.content) {
            addMessage('user', e.content);
        }
        return;
    }
    if (e.type === 'session_fork_created') {
        scheduleLoadSessions();
        return;
    }

    // 后台 agent 完成后，如果 master 空闲，自动触发 master 继续处理通知。
    if (e.type === 'background_runner_resume') {
        if (typeof isSending !== 'undefined' && !isSending) {
            setTimeout(() => triggerResumeForBackgroundAgent(), 100);
        }
        return;
    }

    // 本回合已落盘（master run / resume 结束）
    if (e.type === 'turn_complete') {
        isStopping = false;
        updateComposerButtons();
        if (foregroundStreamSessionId !== currentSession.session_id) {
            loadSession(currentSession.session_id);
        }
        scheduleActivityRefresh();
        window.dispatchEvent(new CustomEvent('cili:turn-complete', {
            detail: { session_id: e.session_id },
        }));
        return;
    }

    // 带 exec_id 的事件全部属于子代理卡片：模型、统计、详情都由 store 处理。
    if (e.exec_id) {
        if (window.AgentCardStore) AgentCardStore.handle(e);
        if (e.type === 'session_start' || e.type === 'session_complete'
            || e.type === 'agent_run_settled') {
            scheduleActivityRefresh();
        }
        // session_start 在后台任务注册前广播，250ms 可能过早；补一次延迟刷新，
        // 保证黄态最终出现（快照仍是服务端权威状态）。
        if (e.type === 'session_start' && e.background) {
            setTimeout(() => {
                if (currentSession && typeof refreshSessionStatus === 'function') {
                    refreshSessionStatus(currentSession.session_id);
                }
            }, 1200);
        }
        return;
    }

    // master 工具实时输出（无 exec_id）
    if (e.type === 'tool_output') {
        handleMasterToolOutput(e);
        return;
    }

    // 无 exec_id 的 text/thinking/tool_use/tool_result：master 自动恢复循环。
    // 本页正持有当前会话的前台流时由请求级渲染负责，避免双份。
    if (foregroundStreamSessionId === currentSession.session_id) return;
    if (e.type === 'text') {
        _handleMasterResumeText(e.content || '');
    } else if (e.type === 'thinking') {
        _handleMasterResumeThinking(e.content || '');
    } else if (e.type === 'tool_use') {
        _handleMasterResumeToolUse(e);
    } else if (e.type === 'tool_result') {
        _handleMasterResumeToolResult(e);
    }
}

// ── master 工具流 ──

function handleMasterToolOutput(e) {
    const entry = toolStreamTimers[e.tool_use_id];
    if (!entry) return;

    if (entry.delayTimer) {
        clearTimeout(entry.delayTimer);
        entry.delayTimer = null;
    }
    if (!entry.div) {
        ensureMasterToolBubble(e.tool_use_id, e.tool);
    }
    if (entry.div && entry.pre) {
        entry.pre.textContent += e.content;
        entry.offset = Math.max(entry.offset || 0, e.offset);
        scrollChatIfNearBottom();
    }
}

// 创建 master 工具输出气泡（chat.js startToolStreaming 的延迟定时器也调用，幂等）
function ensureMasterToolBubble(toolUseId, toolName) {
    const entry = toolStreamTimers[toolUseId];
    if (!entry || entry.div) return;
    if (!currentSession || entry.sessionId !== currentSession.session_id) return;

    const div = document.createElement('div');
    div.className = 'message assistant tool-streaming-bubble';
    div.dataset.toolUseId = toolUseId;

    const contentDiv = document.createElement('div');
    contentDiv.className = 'message-content';

    const title = document.createElement('div');
    title.className = 'streaming-title';
    title.textContent = window.ToolDisplay
        ? `${ToolDisplay.titleText(ToolDisplay.call(toolName, entry.input))} · 执行中…`
        : `⚡ ${toolName} 执行中...`;
    contentDiv.appendChild(title);

    const pre = document.createElement('pre');
    pre.className = 'tool-streaming-output';
    pre.textContent = '';
    contentDiv.appendChild(pre);

    div.appendChild(contentDiv);
    const container = activeTurnContainers.get(entry.sessionId) || chatMessages;
    container.appendChild(div);

    entry.div = div;
    entry.pre = pre;
    // 延迟 5 秒建气泡时也只在用户贴底时跟随：否则长时间无输出的工具会在
    // 用户翻看历史时把视图拽到底部
    if (chatMessages.contains(div)) scrollChatIfNearBottom();
}

// ── master 自动恢复流式渲染 ──

function resetMasterStreamBlocks() {
    _masterResumeOpenBlock = null;
    _resumeAgentSpawnCalls.clear();
}

function _handleMasterResumeText(content) {
    if (_masterResumeOpenBlock && _masterResumeOpenBlock.kind === 'text') {
        _masterResumeOpenBlock.text += content;
        if (_masterResumeOpenBlock.el) {
            const contentEl = _masterResumeOpenBlock.el.querySelector('.message-content');
            if (contentEl) contentEl.innerHTML = renderMarkdownWithLinks(_masterResumeOpenBlock.text);
        } else if (_masterResumeOpenBlock.text.trim()) {
            // 纯空白增量先累积，出现正文再建气泡
            _masterResumeOpenBlock.el = addMessage('assistant', _masterResumeOpenBlock.text);
        }
    } else {
        _finalizeMasterResumeBlock();
        _masterResumeOpenBlock = { kind: 'text', text: content, el: null };
        if (content.trim()) {
            _masterResumeOpenBlock.el = addMessage('assistant', content);
        }
    }
    scrollChatIfNearBottom();
}

function _handleMasterResumeThinking(content) {
    if (_masterResumeOpenBlock && _masterResumeOpenBlock.kind === 'thinking') {
        _masterResumeOpenBlock.text += content;
        _masterResumeOpenBlock.lastAt = Date.now();
        if (_masterResumeOpenBlock.el) {
            const tc = _masterResumeOpenBlock.el.querySelector('.think-content');
            if (tc) tc.innerHTML = renderMarkdownWithLinks(_masterResumeOpenBlock.text);
        }
    } else {
        _finalizeMasterResumeBlock();
        _masterResumeOpenBlock = {
            kind: 'thinking', text: content, el: null,
            startedAt: Date.now(), lastAt: Date.now(),
        };
        const div = addMessage('assistant', '');
        div.classList.add('thinking');
        const contentDiv = div.querySelector('.message-content');
        mountThinkingBlock(contentDiv, {
            label: '思考中...',
            html: renderMarkdownWithLinks(content),
        });
        _masterResumeOpenBlock.el = div;
    }
    scrollChatIfNearBottom();
}

function _handleMasterResumeToolUse(e) {
    _finalizeMasterResumeBlock();
    // 子代理（工作流步骤 / agent spawn）由卡片展示，不渲染调用工具气泡
    const input = e.input && typeof e.input === 'object' ? e.input : {};
    if (e.tool === 'workflow_agent'
            || (e.tool === 'agent' && (input.action || 'spawn') === 'spawn')) {
        if (e.tool === 'agent') _resumeAgentSpawnCalls.add(e.tool_use_id);
        return;
    }
    const div = addMessage('assistant', '');
    div.classList.add('tool');
    const contentDiv = div.querySelector('.message-content');
    ToolDisplay.renderCall(contentDiv, e.tool, e.input);
}

function _handleMasterResumeToolResult(e) {
    _finalizeMasterResumeBlock();
    // 子代理结果已由卡片表示
    if (e.tool === 'workflow_agent') return;
    if (e.tool === 'agent' && _resumeAgentSpawnCalls.has(e.tool_use_id)) {
        _resumeAgentSpawnCalls.delete(e.tool_use_id);
        return;
    }
    const text = typeof e.content === 'string' ? e.content : JSON.stringify(e.content, null, 2);
    // 审批等待中的结果由审批卡代替，不渲染成失败气泡
    if (ToolDisplay.isPendingApproval(text, null)) return;
    const div = addMessage('assistant', '');
    div.classList.add('tool');
    if (e.is_error) {
        div.classList.add('tool-error');
    } else {
        div.classList.add('tool-result');
    }
    const contentDiv = div.querySelector('.message-content');
    ToolDisplay.renderResult(contentDiv, e.tool, text, null, e.is_error);
}

function _finalizeMasterResumeBlock() {
    const block = _masterResumeOpenBlock;
    if (block && block.kind === 'thinking' && block.el) {
        const endedAt = block.lastAt || Date.now();
        const elapsed = block.startedAt ? endedAt - block.startedAt : null;
        setThinkingLabel(block.el, '思考完成', elapsed);
    }
    _masterResumeOpenBlock = null;
}

// 重连时按已应用 offset 补拉 master 工具流（事件流丢失兜底）
async function syncMasterToolStreams() {
    if (!currentWorkspace || !currentSession) return;
    for (const id of Object.keys(toolStreamTimers)) {
        const entry = toolStreamTimers[id];
        if (!entry || !entry.div) continue;
        try {
            const url = `/api/workspaces/${currentWorkspace.uuid}/sessions/${currentSession.session_id}/stream/${id}?offset=${entry.offset || 0}`;
            const resp = await fetch(url);
            if (!resp.ok) continue;
            const data = await resp.json();
            if (data.content) {
                entry.pre.textContent += data.content;
                entry.offset = Math.max(entry.offset || 0, data.offset);
            }
        } catch (e) { /* 补拉失败静默，tool_result SSE 兜底 */ }
    }
}

// ── 后台 agent 完成后触发 master 继续 ──

async function triggerResumeForBackgroundAgent() {
    if (typeof isSending !== 'undefined' && isSending) return;
    if (!currentWorkspace || !currentSession) return;

    const wsUuid = currentWorkspace.uuid;
    const sessionId = currentSession.session_id;

    try {
        const resp = await fetch(`/api/workspaces/${wsUuid}/sessions/${sessionId}/mailbox/resume`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({}),
        });
        if (!resp.ok) {
            console.log('Resume request failed:', resp.status);
        }
    } catch (e) {
        console.log('Resume request error:', e);
    }
}
