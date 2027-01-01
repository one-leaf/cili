/** 占位符是否待用户应答（旧键 completed 只在迁移前的会话里存在）。 */
function _isPendingPlaceholder(meta) {
    if (!meta) return false;
    if (meta.ask_user_completed !== undefined) return meta.ask_user_completed === false;
    return meta.completed === false;
}

// 新流程 ask_user 的真实 tool_result（无占位 meta）：问答已由 tool_use 位置的
// 历史问答卡展示，不再重复渲染普通工具结果气泡。
function _isNewFlowAskUserResult(block, callNames) {
    if (!block || block.kind !== 'tool_result') return false;
    const meta = block.meta || {};
    const toolName = meta.tool_name || (callNames && callNames.get(block.tool_use_id));
    if (toolName !== 'ask_user') return false;
    if (_isPendingPlaceholder(meta)) return false;
    if (meta.ask_user_completed !== undefined || meta.completed !== undefined) return false;
    if (meta.answered) return false;
    const text = typeof block.content === 'string' ? block.content : '';
    if (window.ToolDisplay && typeof ToolDisplay.isPendingApproval === 'function'
            && ToolDisplay.isPendingApproval(text, block.meta)) return false;
    return true;
}

/** 工作流运行结果/回执上的「查看工作流对话」跳转按钮。 */
function appendWorkflowLink(contentDiv, link) {
    if (!link || !link.session_id) return;
    if (link.session_id === currentSession?.session_id) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn btn-small wf-open-conversation';
    btn.textContent = '查看工作流对话';
    if (link.workflow_name) btn.title = `打开工作流「${link.workflow_name}」对话`;
    btn.addEventListener('click', () => {
        if (typeof loadSession === 'function') loadSession(link.session_id);
    });
    contentDiv.appendChild(btn);
}

// ── 思考卡：与工具结果卡一致，标题 + 正文常显（高度由 CSS 限制、内部滚动） ──
function thinkDurationText(ms) {
    return (window.ToolDisplay && typeof ToolDisplay.fmtDuration === 'function')
        ? ToolDisplay.fmtDuration(ms)
        : '';
}

function applyThinkDuration(title, durationMs) {
    if (!title) return;
    let durationEl = title.querySelector('.think-duration');
    const text = thinkDurationText(durationMs);
    if (!text) {
        if (durationEl) durationEl.remove();
        return;
    }
    if (!durationEl) {
        durationEl = document.createElement('span');
        durationEl.className = 'think-duration';
        title.appendChild(durationEl);
    }
    durationEl.textContent = ` · ${text}`;
}

function mountThinkingBlock(contentDiv, { label, html = '', durationMs = null }) {
    const title = document.createElement('div');
    title.className = 'think-title';
    const labelEl = document.createElement('span');
    labelEl.className = 'think-label';
    labelEl.textContent = label;
    title.appendChild(labelEl);
    applyThinkDuration(title, durationMs);
    contentDiv.appendChild(title);

    const thinkContent = document.createElement('div');
    thinkContent.className = 'think-content';
    thinkContent.innerHTML = html;
    contentDiv.appendChild(thinkContent);
    return thinkContent;
}

function setThinkingLabel(messageDiv, label, durationMs = null) {
    if (!messageDiv) return;
    const labelEl = messageDiv.querySelector('.think-label');
    if (labelEl) labelEl.textContent = label;
    applyThinkDuration(messageDiv.querySelector('.think-title'), durationMs);
}

// ── chat.js ── 聊天相关逻辑
// 依赖 app.js 全局变量: currentWorkspace, currentSession, isSending, pendingAttachments,
//   chatMessages, chatInput, composerBtn
// 依赖 utils.js 函数: renderMarkdownWithLinks, escapeHtml, showToast, savePosition
// 依赖 app.js 函数: loadSession, loadSessions

// 在飞回合的输出容器：sessionId → 该回合所有输出的专属容器。
// 本回合的气泡全部渲染进容器，而容器只在「正在查看该会话」时挂在消息区。
// 切走会话时 renderMessages 会清空消息区，容器随之脱离文档但**内容不丢**；
// 切回时 renderMessages 把它重新挂回末尾 —— 于是切走之前与切走期间的输出
// 都在，不必缓存事件再重放。
const activeTurnContainers = new Map();

// 把当前会话在飞回合的输出容器挂到消息区末尾（幂等：已是末尾则原样）。
// 由 renderMessages 在重建消息区之后调用 —— 这就是「切回会话即看到本回合
// 完整输出」的实现点。
function _reattachTurnContainer() {
    if (!currentSession) return;
    const container = activeTurnContainers.get(currentSession.session_id);
    if (container) {
        chatMessages.appendChild(container);
    }
}

// ── 工具输出实时流式显示 ──
// 后端 /stream/{tool_use_id} 端点支持增量读取，_run_bash 边执行边写入；
// 工具实时输出由全局事件流（sse-client.js）推送 tool_output 事件驱动，不再轮询。
// 工具输出显示为独立的消息气泡（类似思考块），执行完毕后自动消失
// 延迟5秒显示：快速执行的工具不会产生气泡闪烁
// （有实时输出事件时 sse-client 会跳过延迟立即建气泡）

const toolStreamTimers = {};  // { tool_use_id: { delayTimer, pre, offset, div } }
// 已发起但还没收到结果的 agent spawn（结果事件用于抑制普通工具气泡）。
// 有上限：default_sink 会抑制 spawn 的 tool_result，条目可能永远等不到删除。
const _pendingAgentSpawnCalls = new Set();
const _PENDING_SPAWN_LIMIT = 500;

// 旧版工作流占位 tool_use（id = task-{8位hex}，用于生成 worker 卡）不渲染成
// 「[调用工具: agent]」气泡。新格式的步骤调用 id 是 task-{run_id}-{index}，
// 必须正常显示，因此只匹配旧占位的精确形态。
function _isHiddenLegacyPlaceholder(block) {
    if (!block || block.kind !== 'tool_call') return false;
    if (block.meta && block.meta.hidden === true) return true;
    return block.name === 'agent' && typeof block.id === 'string'
        && /^task-[0-9a-f]{8}$/.test(block.id);
}
const TOOL_STREAMING_DELAY = 5000; // 5秒后才显示实时输出

function startToolStreaming(toolUseId, toolName, sessionId, input) {
    if (!currentWorkspace || !currentSession) return;
    if (toolStreamTimers[toolUseId]) return;

    // 先记录 entry；5 秒后若无 tool_output 事件，由延迟定时器创建气泡。
    // 记下所属会话：气泡只在仍查看该会话时创建，否则会塞进别的会话界面。
    toolStreamTimers[toolUseId] = {
        delayTimer: null, pre: null, offset: 0, div: null,
        sessionId: sessionId || currentSession.session_id,
        input: input || null,
    };
    toolStreamTimers[toolUseId].delayTimer = setTimeout(() => {
        const entry = toolStreamTimers[toolUseId];
        if (!entry) return;
        entry.delayTimer = null;
        ensureMasterToolBubble(toolUseId, toolName);
    }, TOOL_STREAMING_DELAY);
}

function stopToolStreaming(toolUseId) {
    const entry = toolStreamTimers[toolUseId];
    if (entry) {
        // 清除延迟定时器（如果5秒内完成，气泡还没创建）
        if (entry.delayTimer) clearTimeout(entry.delayTimer);
        // 删除独立的输出气泡（如果已经创建）
        if (entry.div && entry.div.parentNode) {
            entry.div.remove();
        }
        delete toolStreamTimers[toolUseId];
    }
}


// 工作区内相对路径才可在预览面板打开（绝对路径 / UNC 不走工作区预览）
function _isWorkspaceRelativePath(path) {
    const p = String(path || '');
    if (!p) return false;
    return !/^[A-Za-z]:[\\/]/.test(p) && !p.startsWith('/') && !p.startsWith('\\\\');
}

function _openAttachmentPreview(path) {
    if (!_isWorkspaceRelativePath(path)) return;
    if (window.FileTree && typeof window.FileTree.openPreview === 'function') {
        window.FileTree.openPreview(path);
    }
}

// 输入框底部左侧：附件 chip（预览选区 + Ctrl+V 上传文件）
function renderComposerAttachments() {
    _syncEditorChipWorkspace();
    const area = document.getElementById('input-attachments');
    if (!area) return;
    area.innerHTML = '';
    const items = [];

    const ctx = (window.FileTree && typeof window.FileTree.getEditorContext === 'function')
        ? window.FileTree.getEditorContext()
        : null;
    _editorContextChip.ctx = ctx;
    // 仅选中文本才自动附带编辑器上下文；仅打开预览不自动添加附件
    const editorVisible = !!(ctx && ctx.selection) && !(_editorContextChip.suppressedKey
        && _editorContextChip.suppressedKey === _editorContextKey(ctx));
    if (editorVisible) {
        const sel = ctx.selection;
        items.push({
            kind: 'editor',
            path: ctx.path,
            label: sel ? `@${ctx.path}:${sel.startLine}-${sel.endLine}` : `@${ctx.path}`,
            title: sel ? `${ctx.path}:${sel.startLine}-${sel.endLine}` : ctx.path,
        });
    }
    pendingAttachments.forEach((att, idx) => {
        if (editorVisible && att.path === ctx.path) return;
        // 粘贴文本用「粘贴的内容 · 4.9 KB · 128 行」，普通附件用 @文件名，技能用「技能：中文名」
        items.push({
            kind: 'file', idx,
            path: att.path || '',
            label: att.label || `@${att.name}`,
            title: att.path || att.skill || '',
        });
    });

    const wrap = area.parentElement;
    if (items.length === 0) {
        area.hidden = true;
        if (wrap) wrap.classList.remove('has-attachments');
        return;
    }
    area.hidden = false;
    if (wrap) wrap.classList.add('has-attachments');
    items.forEach(item => {
        const chip = document.createElement('span');
        chip.className = 'input-chip';
        const text = document.createElement('span');
        text.className = 'input-chip-text';
        text.textContent = item.label;
        text.title = item.title;
        if (_isWorkspaceRelativePath(item.path)) {
            chip.classList.add('is-previewable');
            text.title = `${item.title}（点击预览）`;
            text.addEventListener('click', () => _openAttachmentPreview(item.path));
        }
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'input-chip-remove';
        remove.title = '移除';
        remove.textContent = '×';
        if (item.kind === 'editor') {
            remove.addEventListener('click', () => {
                _suppressEditorContext(_editorContextKey(_editorContextChip.ctx));
                renderComposerAttachments();
                updateComposerButtons();
            });
        } else {
            remove.addEventListener('click', () => {
                pendingAttachments.splice(item.idx, 1);
                renderComposerAttachments();
                updateComposerButtons();
            });
        }
        chip.appendChild(text);
        chip.appendChild(remove);
        area.appendChild(chip);
    });
}

// ── 编辑器上下文引用 chip（预览选区/打开文件 → 随消息发送）──
let _editorContextChip = { ctx: null, suppressedKey: null, workspaceUuid: null };

const _EDITOR_CTX_SUPPRESS_PREFIX = 'cili_editor_ctx_suppressed:';

function _editorChipWorkspaceUuid() {
    return (typeof currentWorkspace !== 'undefined' && currentWorkspace && currentWorkspace.uuid) || '';
}

function _syncEditorChipWorkspace() {
    const uuid = _editorChipWorkspaceUuid();
    if (_editorContextChip.workspaceUuid === uuid) return;
    _editorContextChip.workspaceUuid = uuid;
    try {
        _editorContextChip.suppressedKey = localStorage.getItem(
            _EDITOR_CTX_SUPPRESS_PREFIX + uuid);
    } catch (e) {
        _editorContextChip.suppressedKey = null;
    }
}

function _suppressEditorContext(key) {
    _syncEditorChipWorkspace();
    _editorContextChip.suppressedKey = key || null;
    try {
        const storageKey = _EDITOR_CTX_SUPPRESS_PREFIX + _editorChipWorkspaceUuid();
        if (key) localStorage.setItem(storageKey, key);
        else localStorage.removeItem(storageKey);
    } catch (e) { /* ignore */ }
}

function _editorContextKey(ctx) {
    if (!ctx || !ctx.path) return null;
    const sel = ctx.selection;
    return sel ? `${ctx.path}:${sel.startLine}-${sel.endLine}` : ctx.path;
}

// 发送后引用即被消费：抑制当前编辑器上下文 chip，直到选区/文件再次变化
// （与点 × 移除同一机制；若用户在编辑器里改选区，会作为新引用重新出现）
function suppressEditorContextChip() {
    if (!(window.FileTree && typeof window.FileTree.getEditorContext === 'function')) return;
    const ctx = window.FileTree.getEditorContext();
    if (ctx && ctx.selection) _suppressEditorContext(_editorContextKey(ctx));
}

function getActiveEditorContext() {
    if (!(window.FileTree && typeof window.FileTree.getEditorContext === 'function')) return null;
    _syncEditorChipWorkspace();
    const ctx = window.FileTree.getEditorContext();
    if (!ctx || !ctx.selection) return null;
    if (_editorContextChip.suppressedKey && _editorContextChip.suppressedKey === _editorContextKey(ctx)) {
        return null;
    }
    return ctx;
}

chatInput.addEventListener('focus', renderComposerAttachments);
window.addEventListener('cili:editor-context-changed', renderComposerAttachments);

// Normalize message content into blocks
function normalizeContent(content) {
    const blocks = [];
    if (typeof content === 'string') {
        blocks.push({ kind: 'text', text: content });
    } else if (Array.isArray(content)) {
        content.forEach(block => {
            if (block.type === 'text') {
                blocks.push({ kind: 'text', text: block.text || '', meta: block.meta || null });
            } else if (block.type === 'image') {
                const source = block.source || {};
                blocks.push({
                    kind: 'image',
                    data: source.data || '',
                    media_type: source.media_type || 'image/png',
                    path: (block.meta && block.meta.path) || '',
                });
            } else if (block.type === 'thinking' || block.type === 'reasoning') {
                blocks.push({ kind: 'thinking', text: block.thinking || block.text || '' });
            } else if (block.type === 'tool_use' || block.type === 'tool_call') {
                // Handle both old format (input dict) and new format (arguments JSON string)
                let input = block.input;
                if (!input && block.arguments) {
                    try {
                        input = JSON.parse(block.arguments);
                    } catch (e) {
                        input = { _raw: block.arguments };
                    }
                }
                blocks.push({ kind: 'tool_call', name: block.name, input: input, id: block.id, meta: block.meta || null });
            } else if (block.type === 'tool_result') {
                blocks.push({ kind: 'tool_result', content: block.content, is_error: block.is_error || false, meta: block.meta || null, tool_use_id: block.tool_use_id || block.tool_call_id });
            }
        });
    }
    return blocks;
}

// Render messages
// 出站文件卡片（send_user_file 落下的 file_card 消息）：连续出现 ≥3 条时折叠成
// 一个附件块——单个文件仍按逐条卡片显示，成批产物不刷屏。
const FILE_CARD_FOLD_THRESHOLD = 3;

function _fileCardGroups(messages) {
    const groups = new Map();  // 消息下标 → { head, cards }
    let i = 0;
    while (i < messages.length) {
        if (!messages[i].meta?.file_card) { i++; continue; }
        let j = i;
        const cards = [];
        while (j < messages.length && messages[j].meta?.file_card) {
            cards.push(messages[j].meta.file_card);
            j++;
        }
        if (cards.length >= FILE_CARD_FOLD_THRESHOLD) {
            for (let k = i; k < j; k++) groups.set(k, { head: k === i, cards });
        }
        i = j;
    }
    return groups;
}

function _renderFileCardGroup(cards) {
    const lines = [`📎 附件（${cards.length} 个）`, ''];
    cards.forEach(card => {
        const note = card.note ? ` —— ${card.note}` : '';
        lines.push(`- [${card.name}](${card.path})${note}`);
    });
    addMessage('assistant', lines.join('\n'));
}

// 兼容旧消息：从 [Attachment]/[Editor context] 文本中恢复附件信息（新消息走 meta.attachment）
function _attachmentFromLegacyText(text) {
    const s = String(text || '');
    let m = s.match(/^\[Attachment\] `([^`]+)`/);
    if (m) return { path: m[1], selection: null };
    m = s.match(/^\[Editor context\]\nThe user selected lines (\d+)-(\d+) from `([^`]+)`:/);
    if (m) return { path: m[3], selection: { startLine: Number(m[1]), endLine: Number(m[2]) } };
    m = s.match(/^\[Editor context\]\nThe user has file `([^`]+)` open/);
    if (m) return { path: m[1], selection: null };
    // 新格式：无选区附件是独立消息里的 <ide_opened_file> 标签
    m = s.match(/^<ide_opened_file>([\s\S]*)<\/ide_opened_file>$/);
    if (m) {
        const decode = (v) => v.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
        return { path: decode(m[1]), selection: null };
    }
    return null;
}

// 用户/助手图片元素：历史视图下发的是路径（base64 已剔除），实时回合仍可能是
// base64。路径图走工作区文件接口，加载失败时降级为占位说明。
function _makeImageEl(block, alt) {
    const placeholder = () => {
        const fallback = document.createElement('span');
        fallback.className = 'image-missing';
        fallback.textContent = '图片已不可用';
        return fallback;
    };
    const imgEl = document.createElement('img');
    if (block.data) {
        imgEl.src = `data:${block.media_type};base64,${block.data}`;
    } else if (block.path && typeof ToolDisplay !== 'undefined' && ToolDisplay.workspaceFileUrl) {
        const url = ToolDisplay.workspaceFileUrl(block.path);
        if (!url) return placeholder();
        imgEl.src = url;
        imgEl.loading = 'lazy';
        imgEl.addEventListener('error', () => imgEl.replaceWith(placeholder()));
    } else {
        // 老会话图片没有落盘路径：不给空 src（会渲染成破图）
        return placeholder();
    }
    imgEl.alt = alt;
    return imgEl;
}

function _renderUserAttachmentChips(container, attachments) {
    if (!container || !attachments || attachments.length === 0) return;
    // 同一回合的附件分散在多条独立消息里，已有一行时追加而不是重建
    let row = container.querySelector('.user-attachments');
    if (!row) {
        row = document.createElement('div');
        row.className = 'user-attachments';
        container.appendChild(row);
    }
    attachments.forEach(att => {
        const chip = document.createElement('span');
        chip.className = 'user-attachment';
        if (att.skill) {
            chip.textContent = `技能：${att.name || att.skill}`;
            chip.title = att.skill;
            row.appendChild(chip);
            return;
        }
        const path = att.path || '';
        const sel = att.selection;
        let label = `@${path}`;
        if (sel && sel.startLine) {
            label = `@${path}:${sel.startLine}-${sel.endLine}`;
        } else if (/^[A-Za-z]:[\\/]/.test(path) || path.startsWith('/')) {
            // 工作区外绝对路径：chip 只显示文件名，完整路径放 title
            label = `@${path.split(/[\\/]/).filter(Boolean).pop() || path}`;
        }
        chip.textContent = label;
        chip.title = path;
        if (_isWorkspaceRelativePath(path)) {
            chip.classList.add('is-previewable');
            chip.title = `${path}（点击预览）`;
            chip.addEventListener('click', () => _openAttachmentPreview(path));
        }
        row.appendChild(chip);
    });
    // 附件 chip 在正文下方（与消息块顺序一致：正文在前、附件在后）
    container.appendChild(row);
}

// 最近一次渲染的会话（workspace:session）：与本次相同说明是同一会话的重建
// （回合落盘/撤销后刷新），应保留用户阅读位置；不同则是切换会话，回到最新。
let _renderedChatSessionKey = null;

// agent 工具结果是否属于 spawn（渲染成子代理卡）。
// 优先看工具调用参数；分页边界上 tool_use 可能不在本页，此时用结果 meta
// 兜底：后台 spawn 带 task_id，前台 spawn 带 phase='done'，status/stop/list
// 都没有这两个字段。
function _isSpawnAgentResult(block, callActions) {
    const action = callActions.get(block.tool_use_id);
    if (action !== undefined) return action === 'spawn';
    const meta = block.meta || {};
    return !!meta.task_id || meta.phase === 'done';
}

function renderMessages(messages) {
    const sessionKey = currentSession
        ? sessionKeyOf(currentWorkspace ? currentWorkspace.uuid : '', currentSession.session_id)
        : null;
    const sameSession = sessionKey !== null && sessionKey === _renderedChatSessionKey;
    // 重建会清空 DOM，先把阅读位置与贴底状态记下来
    const prevScrollTop = chatMessages.scrollTop;
    const wasPinned = isChatPinnedToBottom();
    // 翻历史时按「可见气泡 + 偏移」恢复：content-visibility 下离屏气泡只有
    // 估算高度，直接写回 scrollTop 会落到别的行上
    const scrollAnchor = sameSession && !wasPinned ? captureChatScrollAnchor() : null;
    _renderedChatSessionKey = sessionKey;

    chatMessages.innerHTML = '';
    if (!messages || messages.length === 0) {
        chatMessages.innerHTML = newSessionWelcomeHtml();
        // 空会话也要挂回在飞容器（否则新会话第一条消息切回后看不到输出）。
        // 注意 innerHTML 赋值会清掉已挂的子节点，必须在之后调用。
        _reattachTurnContainer();
        return;
    }

    // 出站文件卡片连续 ≥3 条时折叠（映射：消息下标 → 组）
    const fileGroups = _fileCardGroups(messages);

    // 子代理卡依附于 tool_use：预扫 tool_result 的 meta，按 tool_use_id 关联。
    // 同时记录 tool_use_id → 工具名，旧会话的 tool_result 没有 tool_name 时兜底。
    const callMeta = new Map();
    const callResults = new Map();
    const callNames = new Map();
    const callActions = new Map();
    messages.forEach((msg) => {
        const bs = normalizeContent(msg.content);
        bs.forEach((b) => {
            if (b.kind === 'tool_call' && b.id) {
                callNames.set(b.id, b.name);
                if (b.name === 'agent') {
                    callActions.set(b.id, (b.input || {}).action || 'spawn');
                }
            }
            if (b.kind === 'tool_result' && b.tool_use_id && b.meta) {
                callMeta.set(b.tool_use_id, b.meta);
            }
            if (b.kind === 'tool_result' && b.tool_use_id) {
                callResults.set(b.tool_use_id, b.content);
            }
        });
    });
    const anchoredCalls = new Set();
    // 附件消息独立成条存储：附件 chip 挂到上一条真实用户气泡上
    let lastUserContentDiv = null;

    messages.forEach((msg, idx) => {
        const role = msg.role;
        if (role === 'system') return;
        // 后台 agent 完成通知：LLM 上下文需要但前端不显示
        if (msg.meta?.background_notification) return;

        // send_user_file 的出站文件卡片：成批时整组只渲染一次
        const fileGroup = fileGroups.get(idx);
        if (fileGroup) {
            if (fileGroup.head) _renderFileCardGroup(fileGroup.cards);
            return;
        }

        const msgId = msg.meta?.id;  // 消息唯一 ID，用于分享链接
        const content = msg.content;
        const blocks = normalizeContent(content);

        // For user messages, separate user content from tool results
        if (role === 'user') {
            const textParts = [];
            const imageParts = [];
            const attachmentParts = [];
            const toolResultBlocks = [];
            // 首条 user 里的记忆/接口 baseline、项目指令、工作流面板：不渲染
            const injectedBlocks = new Set(msg.meta?.injected_blocks || []);

            blocks.forEach((block, blockIdx) => {
                if (injectedBlocks.has(blockIdx)) return;
                if (block.kind === 'text' && block.meta && block.meta.attachment) {
                    const att = block.meta.attachment;
                    if (att && typeof att === 'object' && (att.path || att.skill)) attachmentParts.push(att);
                    return;
                }
                if (block.kind === 'text' && block.meta && (block.meta.editor_context || block.meta.file_mention)) return;
                if (block.kind === 'text') {
                    const legacy = _attachmentFromLegacyText(block.text);
                    if (legacy) { attachmentParts.push(legacy); return; }
                }
                if (block.kind === 'text' && block.text) textParts.push(block.text);
                else if (block.kind === 'image') imageParts.push(block);
                else if (block.kind === 'tool_result') toolResultBlocks.push(block);
            });

            // 独立附件消息：chip 并入上一条真实用户气泡，不单独出气泡
            const combinedText = textParts.join('\n');
            const isAttachmentMessage = !!(msg.meta?.attachment || msg.meta?.separate);
            if (isAttachmentMessage && !combinedText && imageParts.length === 0) {
                if (lastUserContentDiv && attachmentParts.length > 0) {
                    _renderUserAttachmentChips(lastUserContentDiv, attachmentParts);
                    return;
                }
            }
            // Only create user bubble if there's actual user content
            if (combinedText || imageParts.length > 0 || attachmentParts.length > 0) {
                const div = addMessage('user', combinedText, msgId, msg.meta?.created_at);
                const contentDiv = div.querySelector('.message-content');
                lastUserContentDiv = contentDiv;
                if (imageParts.length > 0) {
                    const imgContainer = document.createElement('div');
                    imgContainer.className = 'user-images';
                    imageParts.forEach(img => {
                        imgContainer.appendChild(_makeImageEl(img, '用户图片'));
                    });
                    contentDiv.appendChild(imgContainer);
                }
                if (attachmentParts.length > 0) {
                    _renderUserAttachmentChips(contentDiv, attachmentParts);
                }
            }

            // Render tool results as separate tool bubbles
            toolResultBlocks.forEach(block => {
                // 子代理结果：渲染为可折叠的卡片。status/stop/list 的回执也带
                // exec_id，但它们是普通文本结果，不能吞成卡片（实时 SSE 是文字，
                // 刷新后若走卡片就会“消失”）。
                const isSpawnResult = _isSpawnAgentResult(block, callActions);
                if (block.meta && block.meta.exec_id && isSpawnResult) {
                    // 已依附在 tool_use 位置的卡片：不再在 tool_result 位置重复
                    if (anchoredCalls.has(block.tool_use_id)) return;
                    const execId = block.meta.exec_id;
                    const saMsg = {
                        exec_id: execId,
                        task_summary: block.meta.task_summary || '',
                        status: block.meta.status || 'running',
                        phase: block.meta.phase || '',
                        stats: block.meta.stats || null,
                        background: block.meta.background || false,
                        workflow_step: block.meta.workflow_step,
                        step_index: block.meta.step_index,
                        step_name: block.meta.step_name,
                        executor: block.meta.executor,
                        duration_ms: block.meta.duration_ms,
                    };
                    // 尝试从 tool_use 块获取任务摘要（在前面的消息中）
                    // 简单处理：用 exec_id 加载详情
                    renderAgentRef(saMsg, idx, msgId);
                    return;
                }
                // ask_user 等待中 / 工作流运行表单：跳过渲染
                if (block.meta && _isPendingPlaceholder(block.meta)) return;
                if (block.meta && (block.meta.kind === 'workflow_inputs' || block.meta.workflow_inputs)) return;
                if (_isNewFlowAskUserResult(block, callNames)) return;
                const text = typeof block.content === 'string' ? block.content : JSON.stringify(block.content, null, 2);
                // 审批等待中的结果由审批卡代替，不渲染成失败气泡
                if (ToolDisplay.isPendingApproval(text, block.meta)) return;
                const div = addMessage('assistant', '', msgId, msg.meta?.created_at);
                div.classList.add('tool');
                if (block.is_error) {
                    div.classList.add('tool-error');
                } else {
                    div.classList.add('tool-result');
                }
                const contentDiv = div.querySelector('.message-content');
                ToolDisplay.renderResult(
                    contentDiv,
                    (block.meta && block.meta.tool_name) || callNames.get(block.tool_use_id),
                    text,
                    block.meta,
                    block.is_error,
                );
                if (block.meta && block.meta.workflow_link) {
                    appendWorkflowLink(contentDiv, block.meta.workflow_link);
                }
            });

            return;
        }

        // 非用户消息：回合已切换，附件不再并入之前的用户气泡
        lastUserContentDiv = null;
        blocks.forEach(block => {
            // 纯空白文本块（部分 provider 在工具调用前发一个 "\n"）不渲染空气泡
            if (block.kind === 'text' && block.text && block.text.trim()) {
                addMessage(role, block.text, msgId, msg.meta?.created_at);
            } else if (block.kind === 'image') {
                // Image blocks in non-user messages (shouldn't normally happen)
                // Render as an assistant message with the image
                const div = addMessage('assistant', '', msgId, msg.meta?.created_at);
                const contentDiv = div.querySelector('.message-content');
                contentDiv.appendChild(_makeImageEl(block, '图片'));
            } else if (block.kind === 'thinking' && block.text) {
                // 思考块：与工具结果卡一致，标题 + 正文常显
                const div = addMessage('assistant', '', msgId, msg.meta?.created_at);
                div.classList.add('thinking');
                const contentDiv = div.querySelector('.message-content');
                const thinkMs = msg.meta ? msg.meta.thinking_duration_ms : null;
                const hasThinkMs = typeof thinkMs === 'number' && isFinite(thinkMs);
                mountThinkingBlock(contentDiv, {
                    label: hasThinkMs ? '思考完成' : '思考过程',
                    durationMs: hasThinkMs ? thinkMs : null,
                    html: renderMarkdownWithLinks(block.text),
                });
            } else if (block.kind === 'tool_call') {
                if (_isHiddenLegacyPlaceholder(block)) return;
                const input = block.input || {};
                const agentSpawn = block.name === 'agent'
                    && (input.action || 'spawn') === 'spawn';
                if (agentSpawn) {
                    // 卡片直接依附在 tool_use 上：完成态用 tool_result meta，
                    // 运行态由 mountRunning 补挂；这里不再生成调用工具气泡。
                    const meta = callMeta.get(block.id);
                    // 已有 tool_result 但没有执行 meta（如调用报错）：这次调用已经结束，
                    // 不能再挂「等待执行」占位卡，错误由 tool_result 气泡展示
                    if (meta && !meta.exec_id) return;
                    const seed = (meta && meta.exec_id)
                        ? {
                            ...meta,
                            exec_id: meta.exec_id,
                            task_summary: meta.task_summary || input.task || '',
                            status: meta.status || 'running',
                            workflow_step: !!meta.workflow_step,
                            step_index: meta.step_index || 0,
                            step_name: meta.step_name || '',
                            executor: meta.executor || '',
                            duration_ms: meta.duration_ms || 0,
                            background: !!meta.background,
                        }
                        : {
                            // 没有 tool_result（失败/中断/仍在启动）：也先挂一张折叠卡，
                            // 运行中的卡随后由 mountRunning/SSE 绑定 exec_id。
                            exec_id: block.id,
                            pending: true,
                            task_summary: input.task || '子代理任务',
                            status: 'running',
                            workflow_step: false,
                            step_index: 0,
                            step_name: '',
                            executor: '',
                            background: false,
                        };
                    renderAgentRef(seed, idx, msgId);
                    anchoredCalls.add(block.id);
                    return;
                }
                if (block.name === 'todo_write') {
                    // 任务清单更新不展示调用参数，只保留结果成功气泡
                    return;
                }
                const div = addMessage('assistant', '', msgId, msg.meta?.created_at);
                div.classList.add('tool');
                const contentDiv = div.querySelector('.message-content');
                const wfMeta = callMeta.get(block.id);
                const resultMeta = callMeta.get(block.id);
                const resultText = callResults.get(block.id);
                const resultPending = !!(resultMeta && _isPendingPlaceholder(resultMeta));
                if (block.name === 'workflow' && wfMeta
                        && (wfMeta.kind === 'workflow_inputs' || wfMeta.workflow_inputs)) {
                    if (wfMeta.ask_user_completed === true) {
                        renderWorkflowFormSettled(contentDiv, wfMeta);
                    } else {
                        renderWorkflowInputForm(contentDiv, wfMeta.workflow_inputs || {}, block.id);
                    }
                } else if (block.name === 'ask_user'
                           && resultMeta && !resultPending
                           && !block.meta?.answered
                           && !isApprovalInput(block.input)) {
                    // 新流程：真实 tool_use + tool_result → 历史问答卡
                    if (typeof renderAskUserQACard === 'function') {
                        renderAskUserQACard(contentDiv, block.input, resultText);
                    } else {
                        ToolDisplay.renderCall(contentDiv, block.name, block.input);
                    }
                } else if (block.name === 'ask_user' && (!block.meta || !block.meta.answered)) {
                    // Render interactive question/approval card only if unanswered
                    if (!resultMeta && !resultPending) {
                        // 新流程挂起中（尚无 tool_result）：交互卡由待答队列渲染，避免重复
                        ToolDisplay.renderCall(contentDiv, block.name, block.input);
                    } else if (isApprovalInput(block.input)) {
                        renderApprovalCard(contentDiv, block.input, block.id);
                    } else {
                        renderAskUserQuestions(contentDiv, block.input, block.id);
                    }
                } else if (block.name === 'ask_user' && block.meta?.answered
                           && isApprovalInput(block.input)) {
                    // 已结算的审批卡：紧凑展示，不再渲染 JSON 参数
                    const settled = document.createElement('div');
                    settled.className = 'approval-settled';
                    const outcomeText = {
                        approved: '已允许（本次会话）',
                        remembered: '已允许并记住',
                        denied: '已拒绝',
                        expired: '已超时未响应（已按拒绝处理）',
                        aborted: '已终止任务',
                    }[block.meta.answered_outcome] || '已处理';
                    settled.textContent = `🛡️ 审批${outcomeText}`;
                    contentDiv.appendChild(settled);
                } else {
                    ToolDisplay.renderCall(contentDiv, block.name, block.input);
                }
            } else if (block.kind === 'tool_result') {
                // Skip placeholder tool_result for ask_user / workflow run form
                if (block.meta && _isPendingPlaceholder(block.meta)) return;
                if (block.meta && (block.meta.kind === 'workflow_inputs' || block.meta.workflow_inputs)) return;
                const text = typeof block.content === 'string' ? block.content : JSON.stringify(block.content, null, 2);
                if (ToolDisplay.isPendingApproval(text, block.meta)) return;
                const div = addMessage('assistant', '', msgId, msg.meta?.created_at);
                div.classList.add('tool');
                if (block.is_error) {
                    div.classList.add('tool-error');
                } else {
                    div.classList.add('tool-result');
                }
                const contentDiv = div.querySelector('.message-content');
                ToolDisplay.renderResult(
                    contentDiv,
                    (block.meta && block.meta.tool_name) || callNames.get(block.tool_use_id),
                    text,
                    block.meta,
                    block.is_error,
                );
                if (block.meta && block.meta.workflow_link) {
                    appendWorkflowLink(contentDiv, block.meta.workflow_link);
                }
            }
        });
    });

    // 在飞回合的输出容器重新挂回末尾：切回本会话时立刻可见，
    // 不必等下一帧（也覆盖「切回后本回合已不再产生新输出」的情况）
    _reattachTurnContainer();

    if (sameSession) {
        // 同一会话的重建（回合落盘后刷新、撤销后重载）：用户翻历史时不打断，
        // 回到原位置；本来就贴底则继续贴底。
        setChatPinnedToBottom(wasPinned);
        if (wasPinned) {
            scrollChatIfNearBottom(true);
        } else if (scrollAnchor) {
            restoreChatScrollAnchor(scrollAnchor);
        } else {
            chatMessages.scrollTop = prevScrollTop;
        }
    } else {
        // 打开/切回会话属于显式动作：强制回底并恢复贴底
        scrollChatIfNearBottom(true);
    }

    // Render math formulas with MathJax
    if (window.MathJax && window.MathJax.typesetPromise) {
        MathJax.typesetPromise([chatMessages]).catch((err) => console.error('MathJax error:', err));
    }
}

// 渲染子代理引用（可折叠卡片）——委托 sse-client.js 卡片状态机
function renderAgentRef(msg, idx, msgId) {
    const model = AgentCardStore.mountFromHistory(msg);
    if (model && msgId && model.cardEl) model.cardEl.dataset.msgId = msgId;
}

// ── 历史消息分页加载 ──
// 将历史消息插入到聊天区域顶部，保持滚动位置
function prependMessages(messages) {
    if (!messages || messages.length === 0) return;

    // 记录当前滚动位置
    const oldScrollHeight = chatMessages.scrollHeight;
    const oldScrollTop = chatMessages.scrollTop;

    // 找到第一个可见消息元素（用于在其前面插入）
    const firstVisibleChild = chatMessages.firstElementChild;

    // 创建临时容器来渲染新消息
    const fragment = document.createDocumentFragment();

    // tool_use_id → 工具名：本批里没有 tool_use 时靠 tool_result 的 meta 兜底
    const callNames = new Map();
    const callActions = new Map();
    const callMeta = new Map();
    const callResults = new Map();
    messages.forEach((msg) => {
        normalizeContent(msg.content).forEach((b) => {
            if (b.kind === 'tool_call' && b.id) {
                callNames.set(b.id, b.name);
                if (b.name === 'agent') {
                    callActions.set(b.id, (b.input || {}).action || 'spawn');
                }
            }
            if (b.kind === 'tool_result' && b.tool_use_id && b.meta) {
                callMeta.set(b.tool_use_id, b.meta);
            }
            if (b.kind === 'tool_result' && b.tool_use_id) {
                callResults.set(b.tool_use_id, b.content);
            }
        });
    });

    let lastUserContentDiv = null;

    messages.forEach((msg, idx) => {
        const role = msg.role;
        if (role === 'system') return;
        // 后台 agent 完成通知：LLM 上下文需要但前端不显示
        if (msg.meta?.background_notification) return;

        const msgId = msg.meta?.id;
        const content = msg.content;
        const blocks = normalizeContent(content);

        if (role === 'user') {
            const textParts = [];
            const imageParts = [];
            const attachmentParts = [];
            const toolResultBlocks = [];
            // 首条 user 里的记忆/接口 baseline、项目指令、工作流面板：不渲染
            const injectedBlocks = new Set(msg.meta?.injected_blocks || []);

            blocks.forEach((block, blockIdx) => {
                if (injectedBlocks.has(blockIdx)) return;
                if (block.kind === 'text' && block.meta && block.meta.attachment) {
                    const att = block.meta.attachment;
                    if (att && typeof att === 'object' && (att.path || att.skill)) attachmentParts.push(att);
                    return;
                }
                if (block.kind === 'text' && block.meta && (block.meta.editor_context || block.meta.file_mention)) return;
                if (block.kind === 'text') {
                    const legacy = _attachmentFromLegacyText(block.text);
                    if (legacy) { attachmentParts.push(legacy); return; }
                }
                if (block.kind === 'text' && block.text) textParts.push(block.text);
                else if (block.kind === 'image') imageParts.push(block);
                else if (block.kind === 'tool_result') toolResultBlocks.push(block);
            });

            const combinedText = textParts.join('\n');
            const isAttachmentMessage = !!(msg.meta?.attachment || msg.meta?.separate);
            if (isAttachmentMessage && !combinedText && imageParts.length === 0) {
                if (lastUserContentDiv && attachmentParts.length > 0) {
                    _renderUserAttachmentChips(lastUserContentDiv, attachmentParts);
                    return;
                }
            }
            if (combinedText || imageParts.length > 0 || attachmentParts.length > 0) {
                const div = addMessage('user', combinedText, msgId, msg.meta?.created_at, null);
                const contentDiv = div.querySelector('.message-content');
                lastUserContentDiv = contentDiv;
                if (imageParts.length > 0) {
                    const imgContainer = document.createElement('div');
                    imgContainer.className = 'user-images';
                    imageParts.forEach(img => {
                        imgContainer.appendChild(_makeImageEl(img, '用户图片'));
                    });
                    contentDiv.appendChild(imgContainer);
                }
                if (attachmentParts.length > 0) {
                    _renderUserAttachmentChips(contentDiv, attachmentParts);
                }
                fragment.appendChild(div);
            }

            toolResultBlocks.forEach(block => {
                // 只有 spawn 的结果是子代理卡；status/stop/list 回执走普通文本。
                const isSpawnResult = _isSpawnAgentResult(block, callActions);
                if (block.meta && block.meta.exec_id && isSpawnResult) {
                    // 历史分页里 tool_use 一律渲染成普通工具气泡、不挂依附卡，
                    // 所以这里要照常渲染子代理卡片（renderMessages 的
                    // anchoredCalls 去重只属于整段重渲染路径）。
                    const execId = block.meta.exec_id;
                    const saMsg = {
                        exec_id: execId,
                        task_summary: block.meta.task_summary || '',
                        status: block.meta.status || 'running',
                        phase: block.meta.phase || '',
                        stats: block.meta.stats || null,
                        background: block.meta.background || false,
                        workflow_step: block.meta.workflow_step,
                        step_index: block.meta.step_index,
                        step_name: block.meta.step_name,
                        executor: block.meta.executor,
                        duration_ms: block.meta.duration_ms,
                    };
                    AgentCardStore.mountFromHistory(saMsg, fragment);
                    return;
                }
                if (block.meta && _isPendingPlaceholder(block.meta)) return;
                if (block.meta && (block.meta.kind === 'workflow_inputs' || block.meta.workflow_inputs)) return;
                if (_isNewFlowAskUserResult(block, callNames)) return;
                const text = typeof block.content === 'string' ? block.content : JSON.stringify(block.content, null, 2);
                if (ToolDisplay.isPendingApproval(text, block.meta)) return;
                const div = addMessage('assistant', '', msgId, msg.meta?.created_at, null);
                div.classList.add('tool');
                if (block.is_error) {
                    div.classList.add('tool-error');
                } else {
                    div.classList.add('tool-result');
                }
                const contentDiv = div.querySelector('.message-content');
                ToolDisplay.renderResult(
                    contentDiv,
                    (block.meta && block.meta.tool_name) || callNames.get(block.tool_use_id),
                    text,
                    block.meta,
                    block.is_error,
                );
                if (block.meta && block.meta.workflow_link) {
                    appendWorkflowLink(contentDiv, block.meta.workflow_link);
                }
                fragment.appendChild(div);
            });

            return;
        }

        // 非用户消息：回合已切换，附件不再并入之前的用户气泡
        lastUserContentDiv = null;
        blocks.forEach(block => {
            // 纯空白文本块（部分 provider 在工具调用前发一个 "\n"）不渲染空气泡
            if (block.kind === 'text' && block.text && block.text.trim()) {
                const div = addMessage(role, block.text, msgId, msg.meta?.created_at, null);
                fragment.appendChild(div);
            } else if (block.kind === 'thinking' && block.text) {
                const div = addMessage('assistant', '', msgId, msg.meta?.created_at, null);
                div.classList.add('thinking');
                const contentDiv = div.querySelector('.message-content');
                const thinkMs = msg.meta ? msg.meta.thinking_duration_ms : null;
                const hasThinkMs = typeof thinkMs === 'number' && isFinite(thinkMs);
                mountThinkingBlock(contentDiv, {
                    label: hasThinkMs ? '思考完成' : '思考过程',
                    durationMs: hasThinkMs ? thinkMs : null,
                    html: renderMarkdownWithLinks(block.text),
                });
                fragment.appendChild(div);
            } else if (block.kind === 'tool_call') {
                if (_isHiddenLegacyPlaceholder(block)) return;
                if (block.name === 'todo_write') return;
                const div = addMessage('assistant', '', msgId, msg.meta?.created_at, null);
                div.classList.add('tool');
                const contentDiv = div.querySelector('.message-content');
                const wfMeta = callMeta.get(block.id);
                if (block.name === 'workflow' && wfMeta
                        && (wfMeta.kind === 'workflow_inputs' || wfMeta.workflow_inputs)) {
                    if (wfMeta.ask_user_completed === true) {
                        renderWorkflowFormSettled(contentDiv, wfMeta);
                    } else {
                        renderWorkflowInputForm(contentDiv, wfMeta.workflow_inputs || {}, block.id);
                    }
                } else if (block.name === 'ask_user'
                           && wfMeta && !_isPendingPlaceholder(wfMeta)
                           && !block.meta?.answered
                           && !isApprovalInput(block.input)) {
                    if (typeof renderAskUserQACard === 'function') {
                        renderAskUserQACard(contentDiv, block.input, callResults.get(block.id));
                    } else {
                        ToolDisplay.renderCall(contentDiv, block.name, block.input);
                    }
                } else {
                    ToolDisplay.renderCall(contentDiv, block.name, block.input);
                }
                fragment.appendChild(div);
            } else if (block.kind === 'tool_result') {
                if (block.meta && _isPendingPlaceholder(block.meta)) return;
                if (block.meta && (block.meta.kind === 'workflow_inputs' || block.meta.workflow_inputs)) return;
                if (_isNewFlowAskUserResult(block, callNames)) return;
                const text = typeof block.content === 'string' ? block.content : JSON.stringify(block.content, null, 2);
                if (ToolDisplay.isPendingApproval(text, block.meta)) return;
                const div = addMessage('assistant', '', msgId, msg.meta?.created_at, null);
                div.classList.add('tool');
                if (block.is_error) {
                    div.classList.add('tool-error');
                } else {
                    div.classList.add('tool-result');
                }
                const contentDiv = div.querySelector('.message-content');
                ToolDisplay.renderResult(
                    contentDiv,
                    (block.meta && block.meta.tool_name) || callNames.get(block.tool_use_id),
                    text,
                    block.meta,
                    block.is_error,
                );
                if (block.meta && block.meta.workflow_link) {
                    appendWorkflowLink(contentDiv, block.meta.workflow_link);
                }
                fragment.appendChild(div);
            }
        });
    });

    // 插入到顶部
    if (firstVisibleChild) {
        chatMessages.insertBefore(fragment, firstVisibleChild);
    } else {
        chatMessages.appendChild(fragment);
    }

    // 恢复滚动位置（保持用户看到的内容不变）
    const newScrollHeight = chatMessages.scrollHeight;
    chatMessages.scrollTop = oldScrollTop + (newScrollHeight - oldScrollHeight);

    // 渲染数学公式
    if (window.MathJax && window.MathJax.typesetPromise) {
        MathJax.typesetPromise([chatMessages]).catch((err) => console.error('MathJax error:', err));
    }
}

// 加载更多历史消息
async function loadMoreMessages() {
    if (!currentWorkspace || !currentSession || isLoadingMore || !currentSessionHasMore) return;

    const sessionId = currentSession.session_id;
    const epoch = sessionLoadEpoch;
    isLoadingMore = true;
    try {
        const newOffset = currentSessionLoadedOffset;
        const response = await fetch(`/api/workspaces/${currentWorkspace.uuid}/sessions/${sessionId}?limit=50&offset=${newOffset}`);
        const data = await response.json();
        if (epoch !== sessionLoadEpoch || !currentSession || currentSession.session_id !== sessionId) return;

        if (data.messages && data.messages.length > 0) {
            prependMessages(data.messages);
            currentSessionLoadedOffset += data.messages.length;
            currentSessionHasMore = data.has_more;
        } else {
            currentSessionHasMore = false;
        }
    } catch (error) {
        console.error('Failed to load more messages:', error);
    } finally {
        isLoadingMore = false;
    }
}

// 滚动事件监听 - 检测用户滚动到顶部时加载更多消息
const LOAD_MORE_THRESHOLD = 100; // 距离顶部多少像素时触发加载
chatMessages.addEventListener('scroll', () => {
    if (chatMessages.scrollTop <= LOAD_MORE_THRESHOLD && currentSessionHasMore && !isLoadingMore) {
        loadMoreMessages();
    }
});

// ── 单回合流式渲染器（全局事件流驱动，每会话一个） ──
// 两个入口的 SSE 事件分派曾各写一份并已漂移；统一在这里维护。
function createTurnStreamRenderer({ sessionId, turnContainer, addTurnMessage, scrollIfViewing,
                                   onUserMessage = null }) {
    let assistantDiv = null;
    let assistantContent = '';
    let thinkDiv = null;
    let thinkCardDiv = null;
    let thinkStartedAt = null;
    let thinkLastDeltaAt = null;
    let thinkContent = '';
    let assistantRenderQueued = false;
    // 实时结果没有落盘 meta，用本地计时补耗时（历史重载后以 meta.duration_ms 为准）
    const toolStartTimes = new Map();
    let thinkRenderQueued = false;

    // 本流是否属于「用户正在查看的会话」。
    // 回合流在用户切走后仍在消费（服务端要继续跑完并落盘），此时只能写
    // 自己的 turnContainer（已脱离文档，切回时挂回），任何全局 UI ——
    // 任务清单、子代理卡片、队列条、滚动位置 —— 都不能被这条流改动，
    // 否则旧会话的内容会显示到新会话里。
    const isCurrentSession = () =>
        !!currentSession && currentSession.session_id === sessionId;

    function scheduleAssistantRender() {
        if (assistantRenderQueued) return;
        assistantRenderQueued = true;
        requestAnimationFrame(() => {
            assistantRenderQueued = false;
            if (!assistantDiv) return;
            assistantDiv.dataset.rawContent = assistantContent;
            assistantDiv.querySelector('.message-content').innerHTML = renderMarkdownWithLinks(assistantContent);
            scrollIfViewing();
        });
    }

    function scheduleThinkRender() {
        if (thinkRenderQueued || !thinkDiv) return;
        thinkRenderQueued = true;
        requestAnimationFrame(() => {
            thinkRenderQueued = false;
            if (!thinkDiv) return;
            // 正文超出高度上限后卡内滚动：原本贴底则继续跟随最新内容
            const followBottom = thinkDiv.scrollHeight - thinkDiv.scrollTop - thinkDiv.clientHeight < 24;
            thinkDiv.innerHTML = renderMarkdownWithLinks(thinkContent);
            if (followBottom) thinkDiv.scrollTop = thinkDiv.scrollHeight;
            scrollIfViewing();
        });
    }

    function finalizeThinkBlock() {
        if (thinkDiv) {
            // 收尾前先同步补画一次：rAF 节流可能还没执行，而正文/工具事件与
            // 最后一批思考增量常在同一次 SSE 读取里到达，直接清空会丢掉这截尾巴。
            thinkDiv.innerHTML = renderMarkdownWithLinks(thinkContent);
            const endedAt = thinkLastDeltaAt || Date.now();
            setThinkingLabel(thinkCardDiv, '思考完成',
                thinkStartedAt ? endedAt - thinkStartedAt : null);
            thinkDiv = null;
            thinkCardDiv = null;
            thinkStartedAt = null;
            thinkLastDeltaAt = null;
            thinkContent = '';
        }
    }

    function finalizeAssistantBlock() {
        // 与思考块同理：切到工具调用/工具结果前，把节流中的最后一段正文补画出来，
        // 否则 assistantDiv 置 null 后，排队中的 rAF 会因引用为空而放弃渲染。
        if (assistantDiv) {
            assistantDiv.dataset.rawContent = assistantContent;
            assistantDiv.querySelector('.message-content').innerHTML = renderMarkdownWithLinks(assistantContent);
        }
        assistantDiv = null;
        assistantContent = '';
    }

    function handleEvent(event) {
        if (event.type === 'thinking') {
            if (!thinkDiv) {
                const div = addTurnMessage('assistant', '');
                div.classList.add('thinking');
                const contentDiv = div.querySelector('.message-content');
                thinkDiv = mountThinkingBlock(contentDiv, {
                    label: '思考中...',
                });
                thinkCardDiv = div;
                thinkStartedAt = Date.now();
                thinkContent = '';
            }
            thinkContent += event.content;
            thinkLastDeltaAt = Date.now();
            scheduleThinkRender();
        } else if (event.type === 'text') {
            finalizeThinkBlock();
            assistantContent += event.content;
            // 纯空白增量（provider 常在工具调用前发一个 "\n"）先累积，不建空气泡
            if (!assistantDiv) {
                if (assistantContent.trim()) {
                    assistantDiv = addTurnMessage('assistant', assistantContent);
                }
            } else {
                scheduleAssistantRender();
            }
        } else if (event.type === 'tool_use') {
            finalizeThinkBlock();
            // agent spawn 由子代理卡展示，不显示调用工具气泡
            if (event.tool === 'agent') {
                const input = event.input || {};
                const action = input.action || 'spawn';
                if (action === 'spawn') {
                    if (_pendingAgentSpawnCalls.size >= _PENDING_SPAWN_LIMIT) {
                        _pendingAgentSpawnCalls.clear();  // 只用于去重，清空无副作用
                    }
                    _pendingAgentSpawnCalls.add(event.tool_use_id);
                    finalizeAssistantBlock();
                    return;
                }
            }
            if (event.tool === 'todo_write') {
                // 不渲染调用参数卡；只保留下面 tool_result 的成功气泡
                toolStartTimes.set(event.tool_use_id, Date.now());
                finalizeAssistantBlock();
                return;
            }
            const div = addTurnMessage('assistant', '');
            div.classList.add('tool');
            const contentDiv = div.querySelector('.message-content');
            if (event.tool === 'ask_user') {
                if (isApprovalInput(event.input)) {
                    renderApprovalCard(contentDiv, event.input, event.tool_use_id);
                } else {
                    renderAskUserQuestions(contentDiv, event.input, event.tool_use_id);
                }
            } else {
                ToolDisplay.renderCall(contentDiv, event.tool, event.input);
                toolStartTimes.set(event.tool_use_id, Date.now());
                if (event.tool === 'bash' || event.tool === 'python') {
                    startToolStreaming(event.tool_use_id, event.tool, sessionId, event.input);
                }
            }
            finalizeAssistantBlock();
        } else if (event.type === 'tool_result') {
            stopToolStreaming(event.tool_use_id);
            if (event.tool === 'agent' && _pendingAgentSpawnCalls.has(event.tool_use_id)) {
                _pendingAgentSpawnCalls.delete(event.tool_use_id);
                return;
            }
            if (event.tool === 'ask_user') {
                // 先在本回合容器内查找；历史渲染的卡片（如刷新后待答）在活动
                // 消息区里兜底——其他页面先答先得时本页要靠这条事件关闭卡片。
                let askCard = turnContainer.querySelector(`.ask-user-card[data-tool-use-id="${event.tool_use_id}"]`);
                if (!askCard && isCurrentSession()) {
                    askCard = chatMessages.querySelector(`.ask-user-card[data-tool-use-id="${event.tool_use_id}"]`);
                }
                if (askCard) {
                    const btn = askCard.querySelector('.ask-submit');
                    if (btn && !btn.classList.contains('ask-submitted')) {
                        btn.textContent = '✓ 已提交';
                        btn.classList.add('ask-submitted');
                        btn.disabled = true;
                    }
                    askCard.querySelectorAll('.ask-option').forEach(el => el.style.pointerEvents = 'none');
                    askCard.querySelectorAll('input').forEach(el => el.disabled = true);
                    settleAskUserCard(askCard);
                    // 活动视图才刷新全局输入区按钮（其他页面/会话的卡片关闭不影响本页）
                    if (isCurrentSession()) updateComposerButtons();
                }
                return;
            }
            const text = typeof event.content === 'string' ? event.content : JSON.stringify(event.content, null, 2);
            const startedAt = toolStartTimes.get(event.tool_use_id);
            toolStartTimes.delete(event.tool_use_id);
            // 审批等待中的结果由审批卡代替，不渲染成失败气泡
            if (ToolDisplay.isPendingApproval(text, null)) {
                finalizeThinkBlock();
                finalizeAssistantBlock();
                return;
            }
            finalizeThinkBlock();
            const div = addTurnMessage('assistant', '');
            div.classList.add('tool');
            if (event.is_error) {
                div.classList.add('tool-error');
            } else {
                div.classList.add('tool-result');
            }
            const contentDiv = div.querySelector('.message-content');
            const resultMeta = startedAt ? { duration_ms: Date.now() - startedAt } : {};
            if (Array.isArray(event.todos)) resultMeta.todos = event.todos;
            ToolDisplay.renderResult(
                contentDiv,
                event.tool,
                text,
                resultMeta,
                event.is_error,
            );
            finalizeAssistantBlock();
        } else if (event.type === 'session_start') {
            // 卡片挂在全局消息区：仅在仍查看本会话时创建。
            // 切走期间跑完/在跑的子代理，切回时由 history 渲染与 mountRunning 补齐。
            if (isCurrentSession()) renderAgentRunStart(event.exec_id, event.task_summary);
        } else if (event.type === 'session_complete') {
            if (isCurrentSession()) renderAgentRunComplete(event.exec_id, event.stats, event.status);
        } else if (event.type === 'file') {
            const fileNote = event.note ? ` —— ${escapeHtml(event.note)}` : '';
            addTurnMessage('assistant', `📎 [${escapeHtml(event.name)}](${event.path})${fileNote}`);
        } else if (event.type === 'retry_clear') {
            if (assistantDiv) {
                assistantDiv.remove();
                assistantDiv = null;
            }
            assistantContent = '';
            finalizeThinkBlock();
        } else if (event.type === 'user_message') {
            // 回合中途投递的用户消息是新的步骤边界：先收尾当前块，
            // 后续流式内容才会另起气泡接在插入消息之后
            finalizeThinkBlock();
            finalizeAssistantBlock();
            // 回调会改全局队列条状态：切走后不得作用到新会话
            if (onUserMessage && isCurrentSession()) onUserMessage(event);
        } else if (event.type === 'error') {
            addTurnMessage('assistant', `错误: ${escapeHtml(event.content)}`);
        }
    }

    function flush() {
        if (assistantDiv) {
            assistantDiv.dataset.rawContent = assistantContent;
            assistantDiv.querySelector('.message-content').innerHTML = renderMarkdownWithLinks(assistantContent);
        }
        if (thinkDiv) {
            thinkDiv.innerHTML = renderMarkdownWithLinks(thinkContent);
            if (thinkStartedAt !== null) {
                const endedAt = thinkLastDeltaAt || Date.now();
                setThinkingLabel(thinkCardDiv, '思考完成',
                    endedAt - thinkStartedAt);
                thinkStartedAt = null;
                thinkLastDeltaAt = null;
            }
        }
        if (window.MathJax && window.MathJax.typesetPromise) {
            MathJax.typesetPromise([turnContainer]).catch(() => {});
        }
    }

    // 回合收尾/容器清空后放弃内部块引用：下一次回合从头建块
    function reset() {
        assistantDiv = null;
        assistantContent = '';
        thinkDiv = null;
        thinkCardDiv = null;
        thinkStartedAt = null;
        thinkLastDeltaAt = null;
        thinkContent = '';
        assistantRenderQueued = false;
        thinkRenderQueued = false;
        toolStartTimes.clear();
    }

    return { handleEvent, flush, reset };
}

// 子代理（agent run）开始执行时立即渲染占位卡片（POST SSE 推送）
function renderAgentRunStart(execId, taskSummary) {
    AgentCardStore.onStart({ exec_id: execId, task_summary: taskSummary, status: 'running' });
}

// 子代理（agent run）完成时更新卡片状态（POST SSE 不带 stats 时保留已有快照）
function renderAgentRunComplete(execId, stats, status) {
    // status 由后端终态透传；缺失时回落 completed（旧后端兼容）
    AgentCardStore.onComplete({ exec_id: execId, status: status || 'completed', stats });
}

// 是否存在待答的 ask_user / 审批卡（推荐输入按钮据此置灰）。
// 数据属性在卡片渲染时设置，提交/工具结果/停止时清除——历史加载渲染的卡片同样计数。
async function sendMessage() {
    // 先收尾语音转写，再读取输入框内容（未定稿的临时转写会并入正文）
    if (window.CiliVoice) window.CiliVoice.stop();
    let message = chatInput.value.trim();

    // 正文超 7000 字符：发送瞬间转附件，避免撞后端 MAX_TEXT=8000。
    // 只看字符数不看行数——手打的文本是用户有意写的，不能因「行数多」就搬进文件。
    // 待答提问卡/审批卡存在时不做转换：此时正文是「答案」，转附件会让卡片永远悬着。
    const pendingAsk = typeof hasPendingAskUser === 'function' && hasPendingAskUser();
    if (message && isOversizeForSend(message) && !pendingAsk) {
        const snapshot = message;
        if (await attachTextAsFile(snapshot)) {
            chatInput.value = '';
            message = '';
            showToast(`正文已存为「${formatPasteLabel(snapshot)}」，模型会按需读取`, 3500);
        }
        // 失败：保留正文，让用户知道会撞 8000（后端文案已可操作）
    }
    const editorContext = getActiveEditorContext();
    const attachments = [];
    const attachmentPaths = new Set();
    if (editorContext) {
        attachments.push({
            path: editorContext.path,
            selection: editorContext.selection,
            source: 'editor',
        });
        attachmentPaths.add(editorContext.path);
    }
    for (const att of pendingAttachments) {
        if (att.skill) {
            attachments.push({ skill: att.skill, name: att.name, source: 'skill' });
            continue;
        }
        if (attachmentPaths.has(att.path)) continue;
        attachmentPaths.add(att.path);
        attachments.push({
            path: att.path,
            selection: null,
            media_type: att.media_type,
            source: 'upload',
        });
    }
    if (!message && attachments.length === 0) return;

    if (!currentWorkspace) {
        alert('请先选择工作区并创建会话');
        return;
    }

    // 没有可用工作流时不进入模型回合，直接提示先新建工作流。
    if (typeof workflowUnavailable === 'function' && workflowUnavailable()) {
        showToast(WORKFLOW_MISSING_HINT);
        return;
    }

    if (!currentSession) {
        alert('请先选择工作区并创建会话');
        return;
    }

    // 他人会话：发送前明确提示并 fork 到自己的副本，不静默改写别人的会话。
    if (currentSession.owner_mine === false) {
        const owner = currentSession.owner_user_label
            || currentSession.owner_node_name
            || currentSession.owner_node_id
            || '其他节点';
        if (!confirm(`这是 ${owner} 的会话，将创建副本后继续。确定吗？`)) return;
        try {
            const resp = await fetch(
                `/api/workspaces/${currentWorkspace.uuid}/sessions/${currentSession.session_id}/fork`,
                {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ next_steps: '', label: '他人会话副本' }),
                }
            );
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok || !data.session_id) {
                showToast(data.detail || '创建副本失败');
                return;
            }
            await loadSession(data.session_id);
            if (!currentSession) return;
        } catch (e) {
            showToast('创建副本失败: ' + (e.message || e));
            return;
        }
    }

    console.log('Sending message to session:', currentSession.session_id);
    const sessionId = currentSession.session_id;
    // 发送（含排队）即收起推荐并作废在途请求（设计 §2.3）
    if (typeof hideSuggestBar === 'function') hideSuggestBar({ invalidate: true });

    const clientId = makeClientId();
    const attachmentsToSend = attachments.length > 0 ? attachments : null;

    // 重复点击保护：POST 在途时不再发第二条（含排队分支，避免双份入队）
    if (isSending) return;

    // 运行中（或本页已有在飞回合容器，/status 可能滞后）：入队，不做回合容器
    if (sessionRunning || activeTurnContainers.has(sessionId)) {
        try {
            const resp = await fetch(
                `/api/workspaces/${currentWorkspace.uuid}/sessions/${sessionId}/queue`,
                {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        content: message,
                        client_id: clientId,
                        ...(attachmentsToSend ? { attachments: attachmentsToSend } : {}),
                    }),
                }
            );
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok || !data.success) {
                showToast(data.detail || '排队失败，请稍后重试');
                return;
            }
            // 请求期间已切走：消息已入旧会话的队，清输入框 / 队列条都不能动新会话
            if (!currentSession || currentSession.session_id !== sessionId) return;
            chatInput.value = '';
            pendingAttachments = [];
            suppressEditorContextChip();
            renderComposerAttachments();
            upsertQueuedItem(data.item);
            updateComposerButtons();
        } catch (error) {
            console.error('Failed to enqueue message:', error);
            showToast('排队失败: ' + error.message);
        }
        return;
    }

    // Clear input（按钮配色由 updateComposerButtons 统一决定）
    chatInput.value = '';
    pendingAttachments = [];
    suppressEditorContextChip();
    renderComposerAttachments();
    isSending = true;
    sessionRunning = true;
    updateComposerButtons();

    // 清掉新会话的欢迎语：它是 app.js 用 innerHTML 直接设的，不在消息数组里，
    // 因此 renderMessages 不会覆盖它；不清就会一直停在用户第一条消息上方。
    chatMessages.querySelector('.welcome-message')?.remove();

    // Add user message to UI
    const userDiv = addMessage('user', message);
    if (attachmentsToSend) {
        _renderUserAttachmentChips(userDiv.querySelector('.message-content'), attachmentsToSend);
    }

    // 用户消息挂好后再挂回合容器（DOM 顺序 = 显示顺序）：容器归会话视图所有，
    // 切走后仍接收全局事件流，切回时由 renderMessages 挂回。
    SessionViewRegistry.beginTurn(sessionId, { userDiv, attachments: attachmentsToSend });

    // 主动发送是显式动作：无论此前是否在翻历史，都回底并恢复贴底
    scrollChatIfNearBottom(true);

    try {
        const requestBody = { content: message, client_id: clientId };
        if (attachmentsToSend) {
            requestBody.attachments = attachmentsToSend;
        }
        const response = await fetch(
            `/api/workspaces/${currentWorkspace.uuid}/sessions/${sessionId}/messages`,
            {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(requestBody)
            }
        );
        const data = await response.json().catch(() => ({}));
        if (!response.ok || data.accepted === false) {
            const detail = data.detail;
            throw new Error((detail && (detail.message || detail)) || `HTTP ${response.status}`);
        }

        if (data.kind === 'help' && data.text) {
            // 信息类命令不产生回合：用户气泡保留，回复直接追加（服务端已落盘）。
            // 期间可能已切走：不得把帮助文本渲染进别的会话
            SessionViewRegistry.endTurn(sessionId);
            if (currentSession && currentSession.session_id === sessionId) {
                addMessage('assistant', data.text);
            }
        } else if (data.mode === 'pending_answer') {
            // 输入框文本已作为挂起提问的答案提交：原工具线程继续，不追加新消息
            userDiv.remove();
            SessionViewRegistry.endTurn(sessionId);
            if (window.PendingCards) PendingCards.refresh(sessionId);
        } else if (data.queued) {
            // 未拿到执行权：消息留在服务端队列，实际投递时由 user_message 事件补气泡
            userDiv.remove();
            SessionViewRegistry.endTurn(sessionId);
            if (data.item) upsertQueuedItem(data.item);
            showToast('消息已排队，当前回合结束后自动插入');
        }

        // 运行/队列状态以服务端为准（排队分支也刷新：提交期间原回合可能刚结束）
        if (currentSession && currentSession.session_id === sessionId) {
            await refreshSessionStatus(sessionId);
            renderQueueBar();
        }
    } catch (error) {
        console.error('Failed to send message:', error);
        // 请求失败：移除乐观气泡与空回合容器（若服务端其实已受理，turn_complete 会重拉）
        userDiv.remove();
        SessionViewRegistry.endTurn(sessionId);
        if (currentSession && currentSession.session_id === sessionId) {
            addMessage('assistant', '发送消息失败: ' + error.message);
        }
    } finally {
        clearTimeout(window._stopPendingTimer);
        // 只复位本会话的状态：期间切走时 isSending 已由 loadSession 按新会话重置
        if (currentSession && currentSession.session_id === sessionId) {
            isSending = false;
            isStopping = false;
            // 失败/排队路径也要以服务端状态纠正（进程内失败时 sessionRunning
            // 不能停在乐观的 true，否则输入区一直显示停止按钮）
            await refreshSessionStatus(sessionId);
            renderQueueBar();
            updateComposerButtons();
            // 回合结束不打断阅读：仅当用户还贴着底部时跟随
            scrollChatIfNearBottom();
        }
        // 刷新侧边栏，更新会话标题（preview = 最后一条用户消息）
        await loadSessions();
    }
}

// ── Quote (引用) helpers ──

/**
 * Create a quote button for a message element.
 * Clicking it inserts the message text (truncated to 500 chars) into the
 * input box as a quoted block, e.g.:
 *   [引用AI的消息]
 *   > ...
 * [/引用]
 */
function doQuote(messageDiv) {
    const contentDiv = messageDiv.querySelector('.message-content');
    const raw = contentDiv ? contentDiv.textContent.trim() : '';
    if (!raw) return;

    const text = raw.length > 500 ? raw.substring(0, 500) + '...' : raw;
    const quoteText = text.split('\n').map(line => '> ' + line).join('\n') + '\n\n';

    const start = chatInput.selectionStart ?? chatInput.value.length;
    const end = chatInput.selectionEnd ?? chatInput.value.length;
    chatInput.value = chatInput.value.substring(0, start) + quoteText + chatInput.value.substring(end);
    chatInput.focus();
    const newPos = start + quoteText.length;
    chatInput.setSelectionRange(newPos, newPos);
}

function doCopy(messageDiv) {
    const text = messageDiv.dataset.rawContent || messageDiv.querySelector('.message-content').textContent;
    navigator.clipboard.writeText(text).then(() => {
        showToast('已复制');
    });
}

function doShare(msgId) {
    if (!currentWorkspace || !currentSession) return;
    const messageDiv = document.querySelector(`[data-msg-id="${msgId}"]`);
    if (!messageDiv) return;

    let ids;
    if (messageDiv.classList.contains('user')) {
        // user 消息：从该消息开始到结束
        const allMessages = document.querySelectorAll('.message[data-msg-id]');
        let startCollecting = false;
        const idSet = new Set();
        for (const div of allMessages) {
            if (div === messageDiv) startCollecting = true;
            if (startCollecting && div.dataset.msgId) {
                idSet.add(div.dataset.msgId);
            }
        }
        ids = Array.from(idSet).join(',');
    } else {
        // 其他消息：只分享自己
        ids = msgId;
    }

    const url = `${window.location.origin}/s/${currentWorkspace.uuid}/${currentSession.session_id}/${ids}`;
    window.open(url, '_blank');
}

async function doRevert(msgId) {
    if (!currentWorkspace || !currentSession) return;
    if (!confirm('确定要撤销到此消息吗？该消息及其后面的所有消息将被删除。')) return;

    try {
        const resp = await fetch(
            `/api/workspaces/${currentWorkspace.uuid}/sessions/${currentSession.session_id}/revert`,
            {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ msg_id: msgId })
            }
        );

        if (!resp.ok) {
            const err = await resp.json();
            throw new Error(err.detail || `HTTP ${resp.status}`);
        }

        const result = await resp.json();
        showToast(`已撤销 ${result.deleted_count} 条消息`);

        // 重新加载会话
        await loadSession(currentSession.session_id);
    } catch (err) {
        console.error('Failed to revert:', err);
        showToast('撤销失败: ' + err.message);
    }
}

// 消息气泡操作图标：复制 / 朗读 / 引用 / 分享 / 撤销（Material Design 图标，Apache 2.0）
const ACTION_ICONS = {
    copy: '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M16 1H4a2 2 0 0 0-2 2v14h2V3h12V1zm3 4H8a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2zm0 16H8V7h11v14z"/></svg>',
    speak: '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M3 9v6h4l5 5V4L7 9H3zm13.5 3c0-1.77-1.02-3.29-2.5-4.03v8.05c1.48-.73 2.5-2.25 2.5-4.02zM14 3.23v2.06c2.89.86 5 3.54 5 6.71s-2.11 5.85-5 6.71v2.06c4.01-.91 7-4.49 7-8.77s-2.99-7.86-7-8.77z"/></svg>',
    quote: '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M6 17h3l2-4V7H5v6h3zm8 0h3l2-4V7h-6v6h3z"/></svg>',
    share: '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M18 16.08c-.76 0-1.44.3-1.96.77L8.91 12.7c.05-.23.09-.46.09-.7s-.04-.47-.09-.7l7.05-4.11c.54.5 1.25.81 2.04.81 1.66 0 3-1.34 3-3s-1.34-3-3-3-3 1.34-3 3c0 .24.04.47.09.7L8.04 9.81C7.5 9.31 6.79 9 6 9c-1.66 0-3 1.34-3 3s1.34 3 3 3c.79 0 1.5-.31 2.04-.81l7.12 4.16c-.05.21-.08.43-.08.65 0 1.61 1.31 2.92 2.92 2.92 1.61 0 2.92-1.31 2.92-2.92s-1.31-2.92-2.92-2.92z"/></svg>',
    revert: '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M12.5 8c-2.65 0-5.05.99-6.9 2.6L2 7v9h9l-3.62-3.62c1.39-1.16 3.16-1.88 5.12-1.88 3.54 0 6.55 2.31 7.6 5.5l2.37-.78C21.08 11.03 17.15 8 12.5 8z"/></svg>',
};

function makeMessageAction(title, iconKey, onClick) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'msg-action-btn';
    btn.title = title;
    btn.setAttribute('aria-label', title);
    btn.innerHTML = ACTION_ICONS[iconKey] || '';
    btn.addEventListener('click', (e) => {
        e.stopPropagation();
        onClick();
    });
    return btn;
}

// 把 "YYYY-MM-DD HH:MM:SS" 格式化为相对时间：
//   一周内 → 星期X HH:MM
//   一周外 → X月D日 HH:MM
function formatMessageTime(isoStr) {
    if (!isoStr) return '';
    // 兼容两种格式："2026-09-14 12:30:00" 与 "2026-09-14T12:30:00"
    const d = new Date(isoStr.replace(' ', 'T'));
    if (isNaN(d.getTime())) return '';
    const now = new Date();
    const diffDays = Math.floor((now - d) / (24 * 3600 * 1000));
    const hh = String(d.getHours()).padStart(2, '0');
    const mm = String(d.getMinutes()).padStart(2, '0');
    const time = hh + ':' + mm;
    if (diffDays < 7) {
        const weekdays = ['星期日', '星期一', '星期二', '星期三', '星期四', '星期五', '星期六'];
        return weekdays[d.getDay()] + ' ' + time;
    }
    return (d.getMonth() + 1) + '月' + d.getDate() + '日 ' + time;
}

// 批量渲染时合并滚动：每追加一个气泡都同步写 scrollTop 会触发一次布局，
// 50 条历史消息就是 50 次。统一在下一帧滚一次。
let scrollToBottomFrame = null;
function scheduleScrollToBottom() {
    if (scrollToBottomFrame !== null) return;
    scrollToBottomFrame = requestAnimationFrame(() => {
        scrollToBottomFrame = null;
        // 用户翻看历史时不再跟随追加（贴底与否由 scrollChatIfNearBottom 判断）
        scrollChatIfNearBottom();
    });
}

// Add message to UI
// container: 可选，指定添加到哪个容器。默认为 chatMessages。传 null 则不添加。
function addMessage(role, content, msgId, createdAt, container = chatMessages) {
    const messageDiv = document.createElement('div');
    messageDiv.className = `message ${role}`;

    const contentDiv = document.createElement('div');
    contentDiv.className = 'message-content';
    if (content) {
        contentDiv.innerHTML = renderMarkdownWithLinks(content);

        // 检查是否包含图片，如果包含则添加特殊样式
        if (contentDiv.querySelector('img')) {
            messageDiv.classList.add('has-image');
        }
    }

    messageDiv.appendChild(contentDiv);

    // 有内容或有消息 ID 时添加菜单按钮、时间、data-msg-id
    if (content || msgId || createdAt) {
        if (msgId) {
            messageDiv.dataset.msgId = msgId;
        }
        if (content) {
            messageDiv.dataset.rawContent = content;
        }

        // 底部操作行：按钮 + 时间（所有角色气泡都显示）
        const actionsDiv = document.createElement('div');
        actionsDiv.className = 'message-actions';

        // 复制（仅 用户/助手 且有内容）
        if ((role === 'user' || role === 'assistant') && content) {
            actionsDiv.appendChild(makeMessageAction('复制', 'copy', () => doCopy(messageDiv)));
        }
        // 朗读（仅助手消息；浏览器不支持 speechSynthesis 时不渲染）
        if (role === 'assistant' && content && window.CiliTTS) {
            let speakBtn = null;
            speakBtn = makeMessageAction('朗读', 'speak', () => window.CiliTTS.toggle(messageDiv, speakBtn));
            actionsDiv.appendChild(speakBtn);
        }
        // 引用（仅 用户/助手）
        if (role === 'user' || role === 'assistant') {
            actionsDiv.appendChild(makeMessageAction('引用', 'quote', () => doQuote(messageDiv)));
        }
        // 撤销（仅用户消息；青少年模式硬禁，不渲染）
        const teenOn = window.teenStatus && window.teenStatus.enabled;
        if (role === 'user' && msgId && !teenOn) {
            actionsDiv.appendChild(makeMessageAction('撤销', 'revert', () => doRevert(msgId)));
        }
        // 分享（有消息 ID 时；青少年模式 deny_share 时不渲染）
        const teenShareDenied = teenOn && !window.teenStatus.unlocked &&
            (window.teenStatus.policy || {}).deny_share;
        if (msgId && !teenShareDenied) {
            actionsDiv.appendChild(makeMessageAction('分享', 'share', () => doShare(msgId)));
        }

        // 时间标签（紧跟按钮右侧）
        if (createdAt) {
            const timeSpan = document.createElement('span');
            timeSpan.className = 'message-time';
            timeSpan.textContent = formatMessageTime(createdAt);
            timeSpan.title = createdAt;
            actionsDiv.appendChild(timeSpan);
        }

        messageDiv.appendChild(actionsDiv);
    }

    if (container) {
        container.appendChild(messageDiv);
        // 只在追加到「正在显示」的消息区时跟随滚动。容器已脱离文档时（用户切走
        // 去看别的会话）不能动滚动条，否则会把那个会话的视图拽到底部。
        if (container === chatMessages || chatMessages.contains(container)) {
            scheduleScrollToBottom();
        }
    }

    return messageDiv;
}
