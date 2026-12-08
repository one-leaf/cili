// ── sse-client.js ── 全局 SSE 事件流客户端（会话视图路由 + 子代理/工具事件）
//
// 每页只有一条事件流，按工作区订阅；会话级事件用 session_id 路由到
// SessionViewRegistry（活动视图直接渲染，非活动视图只更新离屏 DOM）。
// 依赖 app.js/chat.js 的全局状态与渲染函数；子代理卡片由 agent-cards.js 处理。

// ── 全局状态 ──
let _eventSource = null;          // 当前 EventSource
let _esWasDisconnected = false;   // 曾断线（onopen 时用于对齐）
let _lastBootId = '';             // 上次 hello 的服务端 boot_id（重启即变化）
let _reconnectTimer = null;       // 手动重连监督（403 等 EventSource 不再自动重试的场景）
let _reconnectDelay = 1000;       // 指数退避：1s → 2s → … → 30s
let _authWarned = false;          // 凭据失效只提示一次

// ── 事件流生命周期 ──

function connectEventSource() {
    if (!currentWorkspace) return;
    if (_reconnectTimer) {
        clearTimeout(_reconnectTimer);
        _reconnectTimer = null;
    }
    // 同一工作区已有连接：不重建（切换会话不再重连）
    if (_eventSource) {
        const url = _eventSource.url || '';
        if (url.includes(`workspace_uuid=${encodeURIComponent(currentWorkspace.uuid)}`)) return;
    }
    closeEventSource();
    const params = new URLSearchParams({ workspace_uuid: currentWorkspace.uuid });
    const token = getAccessToken();
    if (token) params.set('token', token);

    const es = new EventSource(`/api/events?${params.toString()}`);
    es.onmessage = (ev) => {
        let msg;
        try {
            msg = JSON.parse(ev.data);
        } catch (e) {
            console.error('解析事件流失败:', e);
            return;
        }
        if (msg && msg.type === 'hello') {
            handleHello(msg);
            return;
        }
        handleBusEvent(msg);
    };
    es.onopen = () => {
        if (_esWasDisconnected) {
            _esWasDisconnected = false;
            alignAfterReconnect();
            // 断线重连常发生在升级重启之后：版本变了立即刷新，不必等定时检查
            if (typeof reloadIfUpgraded === 'function') reloadIfUpgraded();
        }
    };
    es.onerror = () => {
        _esWasDisconnected = true;
        // 非 200（如 403/503）时浏览器把连接置为 CLOSED 且不再自动重试：
        // 由本地监督按指数退避重建 URL（会重新读取最新 token）
        if (es.readyState === EventSource.CLOSED) {
            if (_eventSource === es) _eventSource = null;
            es.close();
            _scheduleReconnect();
        }
    };
    _eventSource = es;
}

function _scheduleReconnect() {
    if (_reconnectTimer) return;
    const delay = _reconnectDelay;
    _reconnectTimer = setTimeout(async () => {
        _reconnectTimer = null;
        _reconnectDelay = Math.min(_reconnectDelay * 2, 30000);
        try {
            const resp = await fetch('/api/workspaces', { cache: 'no-store' });
            if ((resp.status === 401 || resp.status === 403) && !_authWarned) {
                _authWarned = true;
                showToast('连接已断开：登录凭据无效，请重新登录或刷新页面', 6000);
            }
        } catch (e) { /* 服务不可达：继续退避重连 */ }
        connectEventSource();
    }, delay);
}

// hello：确认服务端身份；boot_id 变化说明服务器重启过，在途状态全部作废
function handleHello(hello) {
    _reconnectDelay = 1000;
    _authWarned = false;
    const prev = _lastBootId;
    _lastBootId = hello.boot_id || '';
    if (!prev || !_lastBootId || prev === _lastBootId) return;
    const wasRunning = isSending || sessionRunning;
    if (window.SessionViewRegistry) SessionViewRegistry.dropWorkspace();
    isSending = false;
    isStopping = false;
    sessionRunning = false;
    sessionBackground = { agents: 0, shells: 0, active: 0, items: [] };
    queuedItems = [];
    queuePaused = false;
    queueReason = '';
    renderQueueBar();
    updateComposerButtons();
    if (wasRunning) showToast('服务器已重启，进行中的回合已中断');
    alignAfterReconnect();
}

function closeEventSource(markDisconnected = false) {
    const had = _eventSource !== null;
    if (_eventSource) {
        _eventSource.close();
        _eventSource = null;
    }
    _esWasDisconnected = markDisconnected && had;
}

// 标签页切到后台不主动断开（隐藏页仍要收事件）；回到前台时补一次状态对齐，
// 防止浏览器冻结期间丢弃的事件（队列/回合结束）让界面停在旧状态。
document.addEventListener('visibilitychange', () => {
    if (document.hidden) return;
    connectEventSource();
    if (currentSession && typeof refreshSessionStatus === 'function') {
        refreshSessionStatus(currentSession.session_id);
    }
    if (typeof refreshSessionActivity === 'function') refreshSessionActivity();
});

function isActiveSession(sessionId) {
    return !!(currentSession && currentSession.session_id === sessionId);
}

// 重连对齐：展开中的 running 卡片补拉详情 + 本页工具流按 offset 补拉 +
// 活动会话按 REST 重新对齐（断线期间可能错过 turn_complete/queue_update）。
async function alignAfterReconnect() {
    if (window.AgentCardStore) {
        await AgentCardStore.alignAfterReconnect();
    }
    await syncMasterToolStreams();
    if (!currentSession) return;
    const sessionId = currentSession.session_id;
    // 断线期间可能错过 turn_complete：服务端已空闲则丢弃离屏回合容器，
    // 再按 REST 快照重建（运行中则保留容器并挂回，避免输出缺口）。
    if (typeof refreshSessionStatus === 'function') await refreshSessionStatus(sessionId);
    if (!sessionRunning) SessionViewRegistry.endTurn(sessionId);
    if (typeof loadSession === 'function') await loadSession(sessionId);
}

// 兜底：运行中会话每 12s 拉一次 /status。事件流丢帧/断线期间错过的
// turn_complete 由这里发现「服务端已空闲」并按 REST 快照重建界面。
setInterval(async () => {
    if (document.hidden || !currentSession) return;
    if (typeof isSending !== 'undefined' && isSending) return;
    if (!sessionRunning) return;
    const sessionId = currentSession.session_id;
    try {
        await refreshSessionStatus(sessionId);
    } catch (e) {
        return;
    }
    if (currentSession && currentSession.session_id === sessionId && !sessionRunning) {
        if (window.SessionViewRegistry) SessionViewRegistry.endTurn(sessionId);
        if (typeof loadSession === 'function') loadSession(sessionId);
    }
}, 12000);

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
    if (!e || typeof e !== 'object') return;
    // workflow_agent 的工具结果由子代理信息条表示（历史同样如此），不再渲染普通工具结果气泡
    if (e.type === 'tool_result' && e.tool === 'workflow_agent') return;

    // 工作区级变更：必须在会话路由之前处理（与当前打开哪个会话无关）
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
        if (window.WorkflowPane && WorkflowPane.onBusEvent) WorkflowPane.onBusEvent(e);
        return;
    }
    if (e.type === 'session_changed') {
        handleSessionChanged(e);
        return;
    }
    if (e.type === 'files_changed') {
        scheduleFilesChanged();
        return;
    }
    if (!e.session_id) return;

    // 队列事件：只在活动会话反映到全局队列条（其余会话以切回时 /status 为准）
    if (e.type === 'queue_update') {
        if (isActiveSession(e.session_id)) {
            setQueueState(e.items, e.paused, e.reason);
        }
        return;
    }

    // 回合已落盘：清空离屏回合容器；活动会话重拉落盘内容（含运行/队列状态）
    if (e.type === 'turn_complete') {
        SessionViewRegistry.endTurn(e.session_id);
        // 侧栏活动标记：任一会话收尾都立即对齐一次（不等 5s 轮询）
        if (typeof refreshSessionActivity === 'function') refreshSessionActivity();
        if (isActiveSession(e.session_id)) {
            isStopping = false;
            updateComposerButtons();
            if (typeof loadSession === 'function') loadSession(e.session_id);
            scheduleActivityRefresh();
            // 页面级消费者（上下文仪表/文件树/工作流面板）只关心活动会话
            window.dispatchEvent(new CustomEvent('cili:turn-complete', {
                detail: { session_id: e.session_id },
            }));
        }
        return;
    }

    if (e.type === 'session_fork_created') {
        scheduleLoadSessions();
        return;
    }

    // 后台 agent 完成后，如果 master 空闲，自动触发 master 继续处理通知。
    if (e.type === 'background_runner_resume') {
        if (isActiveSession(e.session_id) && typeof isSending !== 'undefined' && !isSending) {
            setTimeout(() => triggerResumeForBackgroundAgent(), 100);
        }
        return;
    }

    // 带 exec_id 的事件全部属于子代理卡片：仍只渲染活动会话，
    // 非活动会话切回时由历史渲染与 mountRunning 补齐。
    if (e.exec_id) {
        if (!isActiveSession(e.session_id)) return;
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

    // master 工具实时输出（本页有该工具的流式条目才处理）
    if (e.type === 'tool_output') {
        handleMasterToolOutput(e);
        return;
    }

    // 其余会话级事件（text/thinking/tool_use/tool_result/file/retry_clear/error/
    // user_message）：送入会话视图。活动会话没有视图时按需创建。
    SessionViewRegistry.applyEvent(e);
}

function handleSessionChanged(e) {
    const sessionId = e.session_id || '';
    if (e.action === 'deleted' && sessionId) {
        if (window.SessionViewRegistry) SessionViewRegistry.drop(sessionId);
        // 该会话不再会有结果事件：清掉其工具流定时器与待建子代理卡标记，
        // 避免长时间运行下只增不减
        for (const id of Object.keys(toolStreamTimers)) {
            if (toolStreamTimers[id] && toolStreamTimers[id].sessionId === sessionId) {
                stopToolStreaming(id);
            }
        }
        if (isActiveSession(sessionId)) {
            // 作废在途 loadSession：否则旧响应会把已删除会话写回 currentSession
            sessionLoadEpoch++;
            currentSession = null;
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
    }
    scheduleLoadSessions();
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