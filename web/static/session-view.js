// ── session-view.js ── 每会话视图（虚拟表）：在飞回合容器、渲染器与事件路由
//
// 页面只有一个可见消息区，但「本页发起过回合」的每个会话拥有独立的离屏
// 回合容器与渲染器。全局事件流按 session_id 路由进来：活动视图照常渲染并
// 跟随滚动，非活动视图只更新自己的离屏 DOM；切回时 renderMessages 会把
// 容器挂回（activeTurnContainers）。REST 快照仍是权威：turn_complete 后
// 容器清空，下次打开会话按服务端落盘内容重建。
//
// 依赖 chat.js: createTurnStreamRenderer / addMessage / activeTurnContainers
// 依赖 queue-control.js: handleDeliveredBatch / renderQueueBar

const SessionViewRegistry = (() => {
    const views = new Map();  // sessionId -> view
    // 无视图会话的收尾时刻：页面在回合中途刷新/重载时 views 里还没有该会话，
    // endTurn 没有 view 可写 closedAt；若不留痕，turn_complete 之后迟到的
    // error 等残留事件会新建视图并重复渲染一条（刷新后又只剩一条）。
    const closedAtBySession = new Map();

    function isActive(sessionId) {
        return !!(typeof currentSession !== 'undefined'
            && currentSession && currentSession.session_id === sessionId);
    }

    function _attach(view) {
        if (!isActive(view.sessionId)) return;
        if (view.turnContainer.parentNode !== chatMessages) {
            chatMessages.appendChild(view.turnContainer);
        }
    }

    function _create(sessionId) {
        const view = {
            sessionId,
            turnContainer: document.createElement('div'),
            renderer: null,
            // 回合收尾时刻：此后短暂窗口内的迟到流式事件视为残影
            closedAt: 0,
            // 乐观用户气泡：服务端 user_message 事件到达时用它校正合并后的正文
            userDiv: null,
            userAttachments: null,
        };
        view.turnContainer.className = 'turn-stream';
        const addTurnMessage = (role, content) =>
            addMessage(role, content, undefined, undefined, view.turnContainer);
        const scrollIfViewing = () => {
            if (isActive(sessionId)) scrollChatIfNearBottom();
        };
        view.renderer = createTurnStreamRenderer({
            sessionId,
            turnContainer: view.turnContainer,
            addTurnMessage,
            scrollIfViewing,
            onUserMessage: (event) => {
                // 队列投递会改全局队列条：只在活动视图处理
                if (!isActive(sessionId)) return;
                const fresh = handleDeliveredBatch(event);
                const div = view.userDiv;
                if (div && event.content) {
                    // 本页乐观气泡：用服务端合并后的正文校正
                    const contentDiv = div.querySelector('.message-content');
                    if (contentDiv) {
                        contentDiv.innerHTML = renderMarkdownWithLinks(event.content);
                        if (view.userAttachments) {
                            _renderUserAttachmentChips(contentDiv, view.userAttachments);
                        }
                    }
                    div.dataset.rawContent = event.content;
                } else if (fresh && event.content) {
                    // 其他页面/后台泵投递的批次：补一条用户气泡。
                    // 回合进行中投递是安全边界插入，后续流式内容接在它后面：
                    // 气泡必须落在回合容器内，否则会挂在回合末尾（右下方），
                    // 直到回合结束重载才回到插入位置
                    const container = activeTurnContainers.has(sessionId)
                        ? view.turnContainer
                        : chatMessages;
                    addMessage('user', event.content, undefined, undefined, container);
                }
                view.userDiv = null;
                view.userAttachments = null;
            },
        });
        views.set(sessionId, view);
        return view;
    }

    function get(sessionId) {
        return views.get(sessionId) || _create(sessionId);
    }

    // 发起一个回合：清空并挂上本会话的回合容器（必须在乐观用户气泡之后调用，
    // DOM 顺序即显示顺序）。userDiv / attachments 供 user_message 校正。
    function beginTurn(sessionId, { userDiv = null, attachments = null } = {}) {
        const view = get(sessionId);
        closedAtBySession.delete(sessionId);
        view.renderer.reset();
        view.turnContainer.innerHTML = '';
        view.userDiv = userDiv;
        view.userAttachments = attachments;
        view.closedAt = 0;
        activeTurnContainers.set(sessionId, view.turnContainer);
        _attach(view);
        return view;
    }

    // 事件路由：本页已打开（有视图）的会话，或当前活动会话按需建视图。
    // 从未打开过的非活动会话不建离屏 DOM——工作区里其他接入端的后台会话可能
    // 持续产生事件，切回时用 REST 补齐。
    // 收尾后的短暂窗口内到达的流式事件属于上一个已落盘回合（turn_complete
    // 之后才到），重建容器只会留下抓不到历史的残影，丢弃。
    const RESIDUAL_MS = 2000;

    function applyEvent(e) {
        if (!e || !e.session_id) return false;
        let view = views.get(e.session_id);
        const closedAt = (view && view.closedAt) || closedAtBySession.get(e.session_id) || 0;
        // user_message 一定是新回合边界（队列投递），不能被当残影丢弃
        if (!activeTurnContainers.has(e.session_id)
                && closedAt && Date.now() - closedAt < RESIDUAL_MS
                && e.type !== 'user_message') {
            return false;
        }
        if (!view) {
            if (!isActive(e.session_id)) return false;
            view = get(e.session_id);
        }
        // 无在飞回合（如后台通知恢复、定时任务触发）时，新事件重新起容器
        if (!activeTurnContainers.has(e.session_id)) {
            if (e.type === 'user_message') {
                // 用户气泡先落到消息区，回合容器再挂到它后面（DOM 顺序即显示顺序）
                view.renderer.handleEvent(e);
                beginTurn(e.session_id);
                return true;
            }
            beginTurn(e.session_id);
        }
        view.renderer.handleEvent(e);
        _attach(view);
        return true;
    }

    // 回合收尾：落盘后清空离屏内容，界面由随后的 loadSession 重建
    function endTurn(sessionId) {
        const now = Date.now();
        closedAtBySession.set(sessionId, now);
        for (const [sid, t] of closedAtBySession) {
            if (now - t >= RESIDUAL_MS) closedAtBySession.delete(sid);
        }
        const view = views.get(sessionId);
        if (!view) return;
        view.renderer.flush();
        view.renderer.reset();
        view.turnContainer.innerHTML = '';
        if (view.turnContainer.parentNode) view.turnContainer.remove();
        activeTurnContainers.delete(sessionId);
        view.closedAt = now;
        view.userDiv = null;
        view.userAttachments = null;
    }

    function drop(sessionId) {
        if (views.has(sessionId)) endTurn(sessionId);
        views.delete(sessionId);
        closedAtBySession.delete(sessionId);
    }

    function dropWorkspace() {
        for (const sessionId of [...views.keys()]) drop(sessionId);
        closedAtBySession.clear();
    }

    return {
        get,
        beginTurn,
        applyEvent,
        endTurn,
        drop,
        dropWorkspace,
    };
})();

window.SessionViewRegistry = SessionViewRegistry;