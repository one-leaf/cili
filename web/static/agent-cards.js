// ── agent-cards.js ── 子代理卡片模型与渲染
// 依赖 app.js: chatMessages, currentWorkspace, currentSession
// 依赖 utils.js: escapeHtml, renderMarkdownWithLinks
// 依赖 chat.js: normalizeContent
// sse-client.js 只负责事件分派；卡片状态、展开状态、详情渲染全部在这里。

const AgentCardStore = (() => {
    const MODELS = new Map();          // exec_id -> model
    let _sessionKey = null;
    let _seen = new Set();

    // 卡片状态词表。三个域曾经混在一个 Set 里，任一方加词都不会同步，遂拆分：
    //
    // - EXEC_TERMINAL：来自 enums.js（`core/turn/exec_state.py::TERMINAL` 的前端镜像）。
    //   后端 `_finalize` 只写这六个值（`killed` 是进程任务的专属终态，见下）。
    // - `killed`：进程任务被杀，只出现在后台 shell 任务的记录里，不走 ExecStatus。
    // - `deprecated`：旧格式执行日志（无 exec_id），后端 `SessionStore.load_execution`
    //   直接返回这个状态。
    //
    // 卡片的运行/终态判定应当用这张表；`interrupted` 是 cron 与工作流的运行状态，
    // 它们不经 AgentCardStore 渲染，故不在此列。
    const CARD_TERMINAL = new Set([...EXEC_TERMINAL, 'killed', 'deprecated',
        'blocked', 'interrupted']);
    const STATUS_ICONS = {
        completed: '✅',
        error: '❌',
        failed: '❌',
        timeout: '⏱️',
        running: '🔄',
        stopped: '⏹️',
        killed: '⏹️',
        blocked: '⚠️',
        interrupted: '⚠️',
        wrapup: '📝',
        deprecated: '🗑️',
        queued: '⏳',
        // 以下是 phase 的图标（图表同时按 status 与 phase 查），不是状态
        check: '🔍',
        handoff: '🔄',
    };
    const PHASE_TITLES = {
        check: '任务检查中',
        handoff: '任务续跑中',
        finalizing: '任务收尾中',
        stopping: '任务停止中',
    };
    // 卡片在内存里保留的实时块上限：超限后丢弃内存块并标记 needsFullReload，
    // 展开时再从执行日志重新加载（日志侧已有截断）
    const MAX_BLOCKS = 2000;
    const MAX_BLOCK_CHARS = 2 * 1024 * 1024;

    function isTerminalStatus(status) {
        return CARD_TERMINAL.has(status);
    }

    // 历史值归一化：handoff / continuation / check 后端只写进 phase，不写进 status；
    // 若旧执行日志的 metadata 里残留，仍是阶段而非生命周期，折回 running。
    function _normalizeStatus(seed) {
        let status = seed && seed.status ? seed.status : 'running';
        let phase = (seed && seed.phase) || '';
        if (status === 'check') {
            status = 'running';
            phase = phase || 'check';
        } else if (status === 'handoff' || status === 'continuation') {
            status = 'running';
            phase = phase || 'handoff';
        }
        return { status, phase };
    }

    function _workflowStatus(status) {
        switch (status) {
            case 'done': return 'completed';
            case 'blocked': return 'blocked';
            case 'failed': return 'failed';
            case 'stopped': return 'stopped';
            case 'interrupted': return 'interrupted';
            case 'running': return 'running';
            case 'completed': return 'completed';
            default: return status || 'running';
        }
    }

    function _isScriptStep(model) {
        if (!model || !model.workflowStep) return false;
        if (model.executor) return model.executor === 'script';
        return String(model.execId || '').startsWith('wfstep-');
    }

    function _fileViewUrl(path) {
        const ws = currentWorkspace && currentWorkspace.uuid;
        if (!ws || !path) return '';
        return `/v/${encodeURIComponent(ws)}?path=${encodeURIComponent(path)}`;
    }

    function _deriveRunPaths(model) {
        if (!model.runDir && model.resultPath) {
            const idx = String(model.resultPath).lastIndexOf('/');
            if (idx > 0) model.runDir = String(model.resultPath).slice(0, idx);
        }
        if (model.runDir) {
            if (!model.logPath) model.logPath = `${model.runDir}/log.txt`;
            if (!model.metaPath) model.metaPath = `${model.runDir}/meta.json`;
        }
    }

    function _statsFrom(value) {
        if (!value || typeof value !== 'object') return null;
        const src = (value.stats && typeof value.stats === 'object') ? value.stats : value;
        const keys = ['iterations', 'message_count', 'tool_call_count'];
        if (!keys.some(k => Number.isFinite(src[k]))) return null;
        return {
            iterations: Number.isFinite(src.iterations) ? src.iterations : 0,
            message_count: Number.isFinite(src.message_count) ? src.message_count : 0,
            tool_call_count: Number.isFinite(src.tool_call_count) ? src.tool_call_count : 0,
        };
    }

    function _blocksFromMessages(messages) {
        const out = [];
        (messages || []).forEach(message => {
            const role = message.role || 'assistant';
            const epoch = (message._meta && message._meta.epoch) || 0;
            const blocks = typeof normalizeContent === 'function'
                ? normalizeContent(message.content)
                : [];
            // 首条 user 里的记忆/接口 baseline 等注入 block 不进入卡片详情
            // （与聊天区 renderMessages 同口径，避免把系统提示当正文展示）
            const injected = new Set((message._meta && message._meta.injected_blocks) || []);
            blocks.forEach((b, blockIdx) => {
                if (injected.has(blockIdx)) return;
                if (b.kind === 'text' && b.text) {
                    out.push({ kind: 'text', text: b.text, role, epoch });
                } else if (b.kind === 'thinking' && b.text) {
                    out.push({ kind: 'thinking', text: b.text, role, epoch });
                } else if (b.kind === 'tool_call') {
                    out.push({
                        kind: 'tool_use', tool: b.name, input: b.input,
                        toolUseId: b.id, output: '', outputOffset: 0, role, epoch,
                    });
                } else if (b.kind === 'tool_result') {
                    out.push({
                        kind: 'tool_result', content: b.content,
                        isError: b.is_error, toolUseId: b.tool_use_id, role, epoch,
                    });
                }
            });
        });
        return out;
    }

    function _createModel(execId, seed = {}) {
        const norm = _normalizeStatus(seed);
        const model = {
            execId,
            taskSummary: seed.task_summary || seed.task || '',
            workflowStep: !!seed.workflow_step,
            stepIndex: Number(seed.step_index) || 0,
            stepName: seed.step_name || '',
            executor: seed.executor || '',
            durationMs: Number(seed.duration_ms) || 0,
            pending: !!seed.pending,
            status: norm.status,
            phase: norm.phase,
            background: !!seed.background,
            summary: seed.summary || '',
            errorText: seed.error || '',
            blockedReason: seed.blocked_reason || '',
            artifacts: Array.isArray(seed.artifacts) ? seed.artifacts.slice() : [],
            outputs: seed.outputs && typeof seed.outputs === 'object' ? seed.outputs : null,
            resultPath: seed.result_path || '',
            runDir: seed.run_dir || '',
            logPath: seed.log_path || '',
            metaPath: seed.meta_path || '',
            agentSessionId: seed.agent_session_id || '',
            stepRunId: seed.step_run_id || '',
            outdated: !!seed.outdated,
            logLines: Array.isArray(seed.log_lines) ? seed.log_lines.slice() : [],
            logLoading: false,
            // 刷新/切换会话一律折叠；展开只在本次页面内生效
            expanded: false,
            // 详情区（.sa-messages）是独立滚动容器：是否跟随新内容
            detailPinned: true,
            stats: _statsFrom(seed.stats),
            epoch: seed.epoch || 0,
            maxEpochs: seed.max_epochs || 0,
            currentTool: '',
            blocks: [],
            openBlock: null,
            loaded: false,
            needsFullReload: false,
            loading: false,
            cardEl: null,
            headerEl: null,
            detailEl: null,
            bodyEl: null,
            footerEl: null,
            toolBlocks: new Map(),
            blockChars: 0,
        };
        MODELS.set(execId, model);
        return model;
    }

    function _renderHeader(model) {
        if (!model.headerEl) return;
        if (model.workflowStep) {
            _renderWorkflowHeader(model);
            return;
        }
        const stats = model.stats;
        const active = !isTerminalStatus(model.status);
        const statusText = active
            ? (model.currentTool ? `正在: ${model.currentTool}`
                : (PHASE_TITLES[model.phase] || '运行中'))
            : (model.status === 'failed' ? '失败'
                : model.status === 'stopped' || model.status === 'killed' ? '已停止'
                : model.status === 'timeout' ? '超时'
                : model.status === 'wrapup' ? '已收尾'
                : model.status === 'deprecated' ? '已作废' : '完成');
        let meta = stats
            ? `${stats.iterations} 轮 · ${stats.tool_call_count} 次工具`
            : '统计中…';
        meta += ` · ${statusText}`;
        const task = model.taskSummary || '';
        const title = task || (active ? '任务执行中' : '任务已结束');
        const mode = model.background
            ? '<span class="sa-mode-badge">异步</span>'
            : '<span class="sa-mode-badge sa-mode-sync">同步</span>';
        model.headerEl.innerHTML = `
            <span class="sa-icon">${STATUS_ICONS[active ? (model.phase || model.status) : model.status] || (active ? '🔄' : '📋')}</span>
            ${mode}
            <span class="sa-title" title="${escapeHtml(task)}">${escapeHtml(title.length > 60 ? title.substring(0, 60) + '...' : title)}</span>
            <span class="sa-meta">${escapeHtml(meta)}</span>
            <span class="sa-toggle">${model.expanded ? '▼' : '▶'}</span>
        `;
    }

    function _renderWorkflowHeader(model) {
        const active = !isTerminalStatus(model.status);
        const statusText = active ? '运行中'
            : model.status === 'failed' ? '失败'
            : model.status === 'blocked' ? '受阻'
            : model.status === 'interrupted' ? '已中断'
            : model.status === 'stopped' || model.status === 'killed' ? '已停止'
            : model.status === 'timeout' ? '超时'
            : model.status === 'wrapup' ? '已收尾'
            : model.status === 'deprecated' ? '已作废' : '完成';
        const icon = active ? '🔄' : (model.status === 'failed' ? '❌'
            : model.status === 'blocked' || model.status === 'interrupted' ? '⚠️'
            : model.status === 'stopped' || model.status === 'killed' ? '⏹️'
            : model.status === 'deprecated' ? '🗑️' : '✅');
        const name = model.stepName || model.taskSummary || '步骤';
        const prefix = model.stepIndex ? `${model.stepIndex}. ` : '';
        const mode = model.background
            ? '<span class="sa-mode-badge">异步</span>'
            : '<span class="sa-mode-badge sa-mode-sync">同步</span>';
        const parts = [];
        if (model.executor) parts.push(model.executor);
        if (model.durationMs) parts.push(`${Math.round(model.durationMs / 1000)}s`);
        if (model.stats) {
            if (model.stats.tool_call_count > 0) {
                parts.push(`${model.stats.tool_call_count} 次工具`);
            } else if (model.stats.iterations > 0) {
                parts.push(`${model.stats.iterations} 轮`);
            }
        }
        if (model.outdated) parts.push('结果已过期');
        parts.push(statusText);
        const brief = model.summary || model.blockedReason || model.errorText || '';
        const briefHtml = brief
            ? `<span class="sa-wf-brief" title="${escapeHtml(brief)}">${escapeHtml(brief.length > 80 ? brief.slice(0, 80) + '…' : brief)}</span>`
            : '';
        model.headerEl.innerHTML = `
            <span class="sa-icon">${icon}</span>
            ${mode}
            <span class="sa-title">${escapeHtml(prefix + name)}</span>
            ${briefHtml}
            <span class="sa-meta">${escapeHtml(parts.join(' · '))}</span>
            <span class="sa-toggle">${model.expanded ? '▼' : '▶'}</span>
        `;
    }

    function _makeWorkflowLink(label, path) {
        const url = _fileViewUrl(path);
        if (!url) return null;
        const a = document.createElement('a');
        a.className = 'sa-wf-link';
        a.href = url;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.textContent = label;
        a.title = path;
        return a;
    }

    function _renderWorkflowFooter(model) {
        if (!model.footerEl) return;
        if (!model.workflowStep) {
            model.footerEl.style.display = 'none';
            model.footerEl.innerHTML = '';
            return;
        }
        model.footerEl.style.display = '';
        model.footerEl.innerHTML = '';
        const addSection = (title, content) => {
            const sec = document.createElement('div');
            sec.className = 'sa-workflow-section';
            if (title) {
                const head = document.createElement('div');
                head.className = 'sa-workflow-section-title';
                head.textContent = title;
                sec.appendChild(head);
            }
            if (typeof content === 'string') {
                sec.appendChild(document.createTextNode(content));
            } else if (content) {
                sec.appendChild(content);
            }
            model.footerEl.appendChild(sec);
        };
        const summary = model.summary || model.blockedReason || model.errorText || '';
        if (summary) {
            const title = model.status === 'failed' ? '错误'
                : model.status === 'blocked' ? '受阻原因' : '结果摘要';
            const text = model.status === 'failed' ? (model.errorText || summary)
                : (model.blockedReason && model.status === 'blocked' ? model.blockedReason : summary);
            addSection(title, text);
        }
        const links = [];
        const resultPath = model.resultPath || (model.runDir ? `${model.runDir}/result.json` : '');
        const resultLink = _makeWorkflowLink('结果', resultPath);
        if (resultLink) links.push(resultLink);
        const logLink = _makeWorkflowLink('日志', model.logPath);
        if (logLink) links.push(logLink);
        const metaLink = _makeWorkflowLink('证据', model.metaPath);
        if (metaLink) links.push(metaLink);
        if (model.agentSessionId && model.executor !== 'script'
                && window.WorkflowPane
                && typeof window.WorkflowPane.openSessionInNewWindow === 'function') {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'sa-wf-link sa-wf-link-btn';
            btn.textContent = '步骤会话';
            btn.addEventListener('click', (event) => {
                event.stopPropagation();
                window.WorkflowPane.openSessionInNewWindow(model.agentSessionId);
            });
            links.push(btn);
        }
        if (links.length) {
            const row = document.createElement('div');
            row.className = 'sa-wf-links';
            links.forEach((el) => row.appendChild(el));
            addSection('证据与产物', row);
        }
        if (model.artifacts.length) {
            const list = document.createElement('div');
            list.className = 'sa-wf-artifacts';
            model.artifacts.forEach((p) => {
                const a = _makeWorkflowLink(String(p).split('/').pop() || String(p), p);
                if (a) list.appendChild(a);
            });
            if (list.childNodes.length) addSection('产物文件', list);
        }
        if (model.outputs && Object.keys(model.outputs).length) {
            const pre = document.createElement('pre');
            pre.className = 'sa-wf-outputs';
            let text = '';
            try { text = JSON.stringify(model.outputs, null, 2); } catch (e) { text = ''; }
            pre.textContent = text.length > 2000 ? text.slice(0, 2000) + '\n…' : text;
            addSection('关键输出', pre);
        }
        if (!_isScriptStep(model) && model.logLines.length) {
            const pre = document.createElement('pre');
            pre.className = 'sa-log';
            pre.textContent = model.logLines.join('\n');
            addSection('步骤日志', pre);
        }
    }

    function _renderScriptDetail(model) {
        if (!model.bodyEl) return;
        model.bodyEl.innerHTML = '';
        const pre = document.createElement('pre');
        pre.className = 'sa-log';
        const lines = model.logLines || [];
        if (lines.length) {
            pre.textContent = lines.join('\n');
        } else {
            pre.textContent = model.status === 'running' ? '等待日志…' : '（无日志输出）';
            pre.dataset.empty = '1';
        }
        model.bodyEl.appendChild(pre);
        _renderWorkflowFooter(model);
        _scrollDetailIfFollowing(model);
    }

    function _renderBlock(model, block) {
        if (block.kind === 'text') {
            const div = document.createElement('div');
            div.className = `sa-msg ${block.role === 'user' ? 'user' : 'assistant'}`;
            div.innerHTML = renderMarkdownWithLinks(block.text || '');
            block.el = div;
            return div;
        }
        if (block.kind === 'thinking') {
            const div = document.createElement('div');
            div.className = 'sa-msg thinking';
            div.innerHTML = `<div class="think-content">${renderMarkdownWithLinks(block.text || '')}</div>`;
            block.el = div;
            return div;
        }
        if (block.kind === 'tool_use') {
            const div = document.createElement('div');
            div.className = 'sa-msg tool-use';
            const input = block.input;
            const inputStr = typeof input === 'string' ? input : (JSON.stringify(input, null, 2) || '');
            const title = window.ToolDisplay
                ? ToolDisplay.titleText(ToolDisplay.call(block.tool || '', input))
                : `[工具调用: ${block.tool || ''}]`;
            div.innerHTML = `<strong>${escapeHtml(title)}</strong><pre>${escapeHtml(inputStr)}</pre>`;
            block.el = div;
            if (block.toolUseId) model.toolBlocks.set(block.toolUseId, block);
            if (block.output) {
                const pre = document.createElement('pre');
                pre.className = 'sa-tool-output';
                pre.textContent = block.output;
                block.preEl = pre;
                div.appendChild(pre);
            }
            return div;
        }
        if (block.kind === 'tool_result') {
            const content = block.content;
            const text = typeof content === 'string'
                ? content
                : (JSON.stringify(content, null, 2) || '');
            const div = document.createElement('div');
            div.className = 'sa-msg tool-result';
            if (block.isError) div.classList.add('tool-error');
            const callBlock = block.toolUseId ? model.toolBlocks.get(block.toolUseId) : null;
            const title = window.ToolDisplay
                ? ToolDisplay.titleText(ToolDisplay.result(callBlock ? callBlock.tool : '', text, null, block.isError))
                : '[工具结果]';
            div.innerHTML = `<strong>${escapeHtml(title)}</strong><pre>${escapeHtml(text.substring(0, 500))}${text.length > 500 ? '...' : ''}</pre>`;
            block.el = div;
            return div;
        }
        return null;
    }

    function _appendEpochDivider(model, epoch) {
        // 第 1 轮固定在面板最开头，标「第 1 轮」没有信息量；只给续任轮次（>1）加分隔
        if (!epoch || epoch <= 1) return;
        const div = document.createElement('div');
        div.className = 'sa-epoch-divider';
        div.textContent = `第 ${epoch} 轮`;
        model.bodyEl.appendChild(div);
    }

    // 最后一个块是否还有任意部分露在容器可视区（部分显示也算）
    function _lastBlockVisibleIn(box) {
        const last = box.lastElementChild;
        if (!last) return true;
        const boxRect = box.getBoundingClientRect();
        const rect = last.getBoundingClientRect();
        return rect.bottom > boxRect.top && rect.top < boxRect.bottom;
    }

    // 详情区内部跟随：用户停在底部（最后一个块可见）时，新内容自动滚到底
    function _scrollDetailIfFollowing(model) {
        const box = model.bodyEl;
        if (!box || !model.expanded || !model.detailPinned) return;
        box.scrollTop = box.scrollHeight;
    }

    function _appendBlock(model, block) {
        if (!model.bodyEl) return;
        const el = _renderBlock(model, block);
        if (el) {
            model.bodyEl.appendChild(el);
            // 展开中的卡片逐块增高：内部滚动区和聊天区各自跟随
            _scrollDetailIfFollowing(model);
            if (chatMessages.contains(model.bodyEl)) scrollChatIfNearBottom();
        }
    }

    function _renderDetail(model) {
        if (!model.bodyEl) return;
        model.bodyEl.innerHTML = '';
        model.toolBlocks.clear();
        let lastEpoch = null;
        (model.blocks || []).forEach(block => {
            if (block.epoch && block.epoch !== lastEpoch) {
                _appendEpochDivider(model, block.epoch);
                lastEpoch = block.epoch;
            }
            _appendBlock(model, block);
        });
        _renderWorkflowFooter(model);
        _scrollDetailIfFollowing(model);
        scrollChatIfNearBottom();
    }

    // 展开详情：先把折叠期间累积的实时块渲染出来，再补拉完整历史。
    // 工作流步骤的执行日志要等步骤会话落盘后才有，首次展开可能 404，
    // 不能因此把已经收到的实时内容丢掉（否则展开一片空白，只能刷新重来）。
    function _expandDetail(model) {
        if (model.workflowStep && _isScriptStep(model)) {
            _renderScriptDetail(model);
            if (!model.logLines.length && model.logPath) _loadScriptLog(model);
            return;
        }
        if (model.blocks.length) _renderDetail(model);
        else _renderWorkflowFooter(model);
        if (!model.loaded || model.needsFullReload) _loadExecution(model);
    }

    function _trimBlocks(model) {
        if (model.blocks.length <= MAX_BLOCKS && model.blockChars <= MAX_BLOCK_CHARS) {
            return false;
        }
        model.needsFullReload = true;
        model.blocks = [];
        model.openBlock = null;
        model.blockChars = 0;
        if (model.expanded && model.bodyEl) model.bodyEl.innerHTML = '';
        return true;
    }

    function _pushBlock(model, block) {
        model.blockChars += (block.text ? block.text.length : 0)
            + (block.output ? block.output.length : 0);
        model.blocks.push(block);
        // 折叠期间也登记 tool_use，保证工具实时输出能持续累积到展开时展示
        if (block.kind === 'tool_use' && block.toolUseId) {
            model.toolBlocks.set(block.toolUseId, block);
        }
        if (_trimBlocks(model)) return;
        if (model.expanded) {
            const prev = model.blocks.length > 1 ? model.blocks[model.blocks.length - 2] : null;
            if (block.epoch && (!prev || prev.epoch !== block.epoch)) {
                _appendEpochDivider(model, block.epoch);
            }
            _appendBlock(model, block);
            scrollChatIfNearBottom();
        }
    }

    function _updateOpenText(model, kind, content) {
        if (model.openBlock && model.openBlock.kind === kind) {
            model.openBlock.text += content;
            if (model.expanded && model.openBlock.el) {
                if (kind === 'thinking') {
                    const tc = model.openBlock.el.querySelector('.think-content');
                    if (tc) tc.innerHTML = renderMarkdownWithLinks(model.openBlock.text);
                } else {
                    model.openBlock.el.innerHTML = renderMarkdownWithLinks(model.openBlock.text);
                }
                // 展开中的文字块逐段增高：内部滚动区和聊天区各自跟随
                _scrollDetailIfFollowing(model);
                if (chatMessages.contains(model.openBlock.el)) scrollChatIfNearBottom();
            }
            return;
        }
        model.openBlock = { kind, text: content, epoch: model.epoch || 1 };
        _pushBlock(model, model.openBlock);
    }

    function _onToolUse(model, e) {
        model.openBlock = null;
        _pushBlock(model, {
            kind: 'tool_use',
            tool: e.tool,
            input: e.input,
            toolUseId: e.tool_use_id,
            output: '',
            outputOffset: 0,
            epoch: model.epoch || 1,
        });
    }

    function _onToolResult(model, e) {
        model.openBlock = null;
        _pushBlock(model, {
            kind: 'tool_result',
            content: e.content,
            isError: !!e.is_error,
            toolUseId: e.tool_use_id,
            epoch: model.epoch || 1,
        });
    }

    function _onToolOutput(model, e) {
        const block = model.toolBlocks.get(e.tool_use_id);
        if (!block) return;
        const offset = Number.isFinite(e.offset) ? e.offset : null;
        if (offset !== null && offset <= (block.outputOffset || 0)) return;
        block.output += e.content || '';
        if (offset !== null) {
            block.outputOffset = Math.max(block.outputOffset || 0, offset);
        }
        if (model.expanded) {
            if (!block.preEl && block.el) {
                const pre = document.createElement('pre');
                pre.className = 'sa-tool-output';
                block.el.appendChild(pre);
                block.preEl = pre;
            }
            if (block.preEl) block.preEl.textContent = block.output;
            _scrollDetailIfFollowing(model);
            scrollChatIfNearBottom();
        }
    }

    async function _loadScriptLog(model) {
        if (model.logLoading || model.logLines.length || !model.logPath) return;
        const ws = currentWorkspace && currentWorkspace.uuid;
        if (!ws) return;
        model.logLoading = true;
        try {
            const encoded = String(model.logPath).split('/').map(encodeURIComponent).join('/');
            const resp = await fetch(
                `/api/workspaces/${encodeURIComponent(ws)}/files/${encoded}`,
                { cache: 'no-store' });
            if (!resp.ok) return;
            const text = await resp.text();
            if (model.logLines.length) return;
            const lines = text ? text.replace(/\r\n?/g, '\n').replace(/\n$/, '').split('\n') : [];
            model.logLines = lines.slice(-5000);
            if (model.expanded && _isScriptStep(model)) _renderScriptDetail(model);
        } catch (e) { /* 日志证据不可用时保留空状态 */ } finally {
            model.logLoading = false;
        }
    }

    async function _loadExecution(model) {
        if (model.workflowStep && (_isScriptStep(model) || !model.agentSessionId)) return;
        if (model.loading) return;
        const ws = currentWorkspace && currentWorkspace.uuid;
        const sid = currentSession && currentSession.session_id;
        if (!ws || !sid) return;
        // 异步补拉完成后内容可能大幅变高：先记住是否贴底，回来时再决定跟不跟
        const wasPinned = isChatPinnedToBottom();
        model.loading = true;
        try {
            const resp = await fetch(`/api/workspaces/${ws}/sessions/${sid}/executions/${model.execId}`);
            if (!resp.ok) return;
            const data = await resp.json();
            const stats = _statsFrom(data.stats || (data.metadata && data.metadata.stats));
            if (stats) model.stats = stats;
            model.blocks = _blocksFromMessages(data.messages || []);
            model.blockChars = model.blocks.reduce(
                (n, b) => n + ((b.text || '').length + (b.output || '').length), 0
            );
            model.toolBlocks.clear();
            model.blocks.forEach(b => {
                if (b.kind === 'tool_use' && b.toolUseId) {
                    model.toolBlocks.set(b.toolUseId, b);
                }
            });
            const last = model.blocks[model.blocks.length - 1];
            model.openBlock = last && (last.kind === 'text' || last.kind === 'thinking')
                ? last : null;
            model.loaded = true;
            model.needsFullReload = false;
            _renderHeader(model);
            if (model.expanded) {
                _renderDetail(model);
                if (wasPinned) scrollChatIfNearBottom(true);
            }
        } catch (err) {
            console.error('加载执行详情失败:', err);
        } finally {
            model.loading = false;
        }
    }

    function _liveContainer() {
        try {
            if (typeof activeTurnContainers !== 'undefined' && currentSession) {
                const container = activeTurnContainers.get(currentSession.session_id);
                if (container) return container;
            }
        } catch (e) { /* 回退到 chatMessages */ }
        return chatMessages;
    }

    function _liveModel(execId) {
        let model = MODELS.get(execId);
        if (!model) {
            model = _createModel(execId, { status: 'running' });
            _ensureCard(model, _liveContainer());
        }
        return model;
    }

    function _ensureCard(model, container = null, forceMove = false) {
        if (!model.cardEl) {
            const card = document.createElement('div');
            card.className = 'message assistant session-card';
            card.dataset.execId = model.execId;

            const header = document.createElement('div');
            header.className = 'session-header';

            const detail = document.createElement('div');
            detail.className = 'session-detail';

            const body = document.createElement('div');
            body.className = 'sa-messages';
            detail.appendChild(body);
            const footer = document.createElement('div');
            footer.className = 'sa-workflow-footer';
            footer.style.display = 'none';
            detail.appendChild(footer);
            // 详情区有 max-height 且自己滚动：跟随状态按「最后一个块是否露在区内」判断
            body.addEventListener('scroll', () => {
                model.detailPinned = _lastBlockVisibleIn(body);
            }, { passive: true });

            card.appendChild(header);
            card.appendChild(detail);
            header.addEventListener('click', () => toggle(model.execId));

            if (model.workflowStep) card.classList.add('workflow-step');
            model.cardEl = card;
            model.headerEl = header;
            model.detailEl = detail;
            model.bodyEl = body;
            model.footerEl = footer;
        }
        // 历史首次出现时可把运行中卡片从本轮回合容器移回历史位置；
        // 同一 exec_id 的后续引用只更新模型，不再移动。
        const target = container || chatMessages;
        if (target && (forceMove || !model.cardEl.parentNode)) {
            if (model.cardEl.parentNode !== target) target.appendChild(model.cardEl);
        }
        model.cardEl.classList.toggle('workflow-step', !!model.workflowStep);
        model.detailEl.style.display = model.expanded ? 'block' : 'none';
        _renderHeader(model);
        if (model.expanded) _expandDetail(model);
        // 卡片插入会改变消息区高度：贴底时立即跟随，否则视图掉队后
        // 用户随便一滚就会被判成「在翻历史」，自动跟随从此关掉
        if (model.cardEl.parentNode && chatMessages.contains(model.cardEl)) {
            scrollChatIfNearBottom();
        }
        return model.cardEl;
    }

    function toggle(execId) {
        const model = MODELS.get(execId);
        if (!model) return;
        // 展开会让内容瞬间变高，事后按距离判断已经失效：先记住是否贴底
        const wasPinned = isChatPinnedToBottom();
        model.expanded = !model.expanded;
        if (model.detailEl) {
            model.detailEl.style.display = model.expanded ? 'block' : 'none';
        }
        _renderHeader(model);
        if (model.expanded) {
            _expandDetail(model);
            // 原本停在底部：展开后强制跟随（正在翻历史则保持原地）
            if (wasPinned) scrollChatIfNearBottom(true);
        }
    }

    function mountFromHistory(seed, container = null) {
        if (!seed || !seed.exec_id) return null;
        let model = MODELS.get(seed.exec_id);
        if (!model) {
            model = _createModel(seed.exec_id, seed);
        } else {
            if (seed.task_summary) model.taskSummary = seed.task_summary;
            if (seed.workflow_step !== undefined) model.workflowStep = !!seed.workflow_step;
            if (seed.step_index !== undefined) model.stepIndex = Number(seed.step_index) || 0;
            if (seed.step_name !== undefined) model.stepName = seed.step_name || '';
            if (seed.executor !== undefined) model.executor = seed.executor || '';
            if (seed.duration_ms !== undefined) model.durationMs = Number(seed.duration_ms) || 0;
            if (seed.pending !== undefined) model.pending = !!seed.pending;
            const norm = _normalizeStatus(seed);
            if ((seed.status || seed.phase)
                && (isTerminalStatus(norm.status) || !isTerminalStatus(model.status))) {
                model.status = norm.status;
                model.phase = norm.phase;
            }
            if (seed.background !== undefined) model.background = !!seed.background;
            const stats = _statsFrom(seed.stats);
            if (stats) model.stats = stats;
        }
        const firstInHistory = !_seen.has(seed.exec_id);
        _seen.add(seed.exec_id);
        _ensureCard(model, container, firstInHistory);
        return model;
    }

    // 接管先前的 tool_use 占位卡（无 tool_result 时渲染的「（等待执行）」卡）：
    // 同一步骤编号的 pending 占位卡改挂到真实 exec_id 下，避免出现两张卡。
    // 历史里可能残留多次运行的占位卡，倒序从最新的一张开始接管。
    // 已有 exec_id 对应的实时模型时，丢弃占位卡并复用实时模型。
    function _adoptPendingWorkflowCard(stepIndex, execId) {
        const existing = execId ? MODELS.get(execId) : null;
        if (!stepIndex) return existing;
        for (const [key, candidate] of [...MODELS.entries()].reverse()) {
            if (!candidate.workflowStep || !candidate.pending) continue;
            if (candidate.stepIndex !== stepIndex) continue;
            MODELS.delete(key);
            candidate.pending = false;
            if (existing && existing !== candidate) {
                if (candidate.cardEl && candidate.cardEl.parentNode) candidate.cardEl.remove();
                return existing;
            }
            if (execId) {
                candidate.execId = execId;
                if (candidate.cardEl) candidate.cardEl.dataset.execId = execId;
                MODELS.set(execId, candidate);
            } else {
                MODELS.set(key, candidate);
            }
            return candidate;
        }
        return existing;
    }

    function _applyWorkflowMeta(model, e) {
        if (e.summary !== undefined) model.summary = e.summary || '';
        if (e.error !== undefined) model.errorText = e.error || '';
        if (e.blocked_reason !== undefined) model.blockedReason = e.blocked_reason || '';
        if (e.artifacts !== undefined) {
            model.artifacts = Array.isArray(e.artifacts) ? e.artifacts.slice() : [];
        }
        if (e.result_path !== undefined) model.resultPath = e.result_path || '';
        if (e.run_dir !== undefined) model.runDir = e.run_dir || '';
        if (e.log_path !== undefined) model.logPath = e.log_path || '';
        if (e.meta_path !== undefined) model.metaPath = e.meta_path || '';
        if (e.agent_session_id !== undefined) model.agentSessionId = e.agent_session_id || '';
        if (e.step_run_id !== undefined) model.stepRunId = e.step_run_id || '';
        if (e.outdated !== undefined) model.outdated = !!e.outdated;
        _deriveRunPaths(model);
    }

    function onStart(e) {
        let model = MODELS.get(e.exec_id);
        if (!model && e.workflow_step) {
            model = _adoptPendingWorkflowCard(Number(e.step_index) || 0, e.exec_id);
        }
        if (model) {
            model.pending = false;
            if (e.task_summary) model.taskSummary = e.task_summary;
            if (e.workflow_step !== undefined) model.workflowStep = !!e.workflow_step;
            if (e.step_index !== undefined) model.stepIndex = Number(e.step_index) || 0;
            if (e.step_name !== undefined) model.stepName = e.step_name || '';
            if (e.executor !== undefined) model.executor = e.executor || '';
            if (e.background !== undefined) model.background = !!e.background;
            if (e.agent_session_id !== undefined) model.agentSessionId = e.agent_session_id || '';
            if (e.step_run_id !== undefined) model.stepRunId = e.step_run_id || '';
            model.status = 'running';
            model.phase = 'running';
            if (model.workflowStep && model.cardEl) model.cardEl.classList.add('workflow-step');
        } else {
            model = _createModel(e.exec_id, {
                task_summary: e.task_summary || '',
                status: 'running',
                background: !!e.background,
                workflow_step: e.workflow_step,
                step_index: e.step_index,
                step_name: e.step_name,
                executor: e.executor,
                agent_session_id: e.agent_session_id,
                step_run_id: e.step_run_id,
            });
        }
        _ensureCard(model, _liveContainer());
    }

    function onProgress(e) {
        let model = MODELS.get(e.exec_id);
        if (!model) {
            model = _createModel(e.exec_id, { status: 'running' });
            _ensureCard(model, _liveContainer());
        }
        const stats = _statsFrom(e.stats);
        if (stats) model.stats = stats;
        // 终态不可被迟到的进度事件回退；续任由 agent_epoch_started 显式恢复 running
        if (e.status && (!isTerminalStatus(model.status) || e.status !== 'running')) {
            model.status = e.status;
        }
        if (e.phase !== undefined && !isTerminalStatus(model.status)) {
            model.phase = e.phase || '';
        }
        if (e.epoch) model.epoch = e.epoch;
        model.currentTool = e.current_tool || '';
        _renderHeader(model);
    }

    function onEpochStarted(e) {
        let model = MODELS.get(e.exec_id);
        if (!model) {
            model = _createModel(e.exec_id, { status: 'running' });
            _ensureCard(model, _liveContainer());
        }
        const stats = _statsFrom(e.stats);
        if (stats) model.stats = stats;
        model.epoch = e.epoch || model.epoch;
        model.maxEpochs = e.max_epochs || model.maxEpochs;
        // 续任 epoch 开始：AgentRun 仍在进行，状态必须回到 running
        if (isTerminalStatus(model.status)) {
            model.status = 'running';
        }
        model.phase = 'handoff';
        _renderHeader(model);
    }

    function onComplete(e) {
        let model = MODELS.get(e.exec_id);
        if (!model && e.workflow_step) {
            model = _adoptPendingWorkflowCard(Number(e.step_index) || 0, e.exec_id);
        }
        if (!model) model = _createModel(e.exec_id, {});
        model.pending = false;
        if (e.duration_ms !== undefined) model.durationMs = Number(e.duration_ms) || 0;
        if (e.workflow_step !== undefined) model.workflowStep = !!e.workflow_step;
        if (e.step_index !== undefined) model.stepIndex = Number(e.step_index) || 0;
        if (e.step_name) model.stepName = e.step_name;
        if (e.executor) model.executor = e.executor;
        if (model.workflowStep) _applyWorkflowMeta(model, e);
        const incomingStatus = model.workflowStep ? _workflowStatus(e.status) : e.status;
        // 只有终态才能写 finished：非终态（如 running/handoff）一律忽略
        if (isTerminalStatus(incomingStatus)) {
            // 数字越大越优先：同一 exec 多次收到终态时保留「更严重」的那个
            const rank = { completed: 0, deprecated: 0, blocked: 1, stopped: 1,
                           killed: 1, interrupted: 1, error: 2, failed: 2, timeout: 2 };
            const cur = rank[model.status] !== undefined ? rank[model.status] : -1;
            const next = rank[incomingStatus];
            if (next > cur || !isTerminalStatus(model.status)) {
                model.status = incomingStatus;
                model.phase = 'done';
            }
        }
        const stats = _statsFrom(e.stats);
        if (stats) model.stats = stats;
        _renderHeader(model);
        if (model.expanded) {
            if (model.workflowStep && _isScriptStep(model)) {
                _renderScriptDetail(model);
                if (!model.logLines.length && model.logPath) _loadScriptLog(model);
            } else {
                if (model.workflowStep) _renderWorkflowFooter(model);
                _loadExecution(model);
            }
        }
    }

    function onWorkflowLog(e) {
        let model = MODELS.get(e.exec_id);
        if (!model) {
            model = _createModel(e.exec_id, {
                status: 'running',
                workflow_step: true,
                step_index: e.step_index,
                step_name: e.step_name,
                executor: e.executor,
                agent_session_id: e.agent_session_id,
                step_run_id: e.step_run_id,
            });
            _ensureCard(model, _liveContainer());
        }
        model.pending = false;
        model.workflowStep = true;
        if (e.step_name) model.stepName = e.step_name;
        if (e.step_index !== undefined) model.stepIndex = Number(e.step_index) || 0;
        if (e.executor) model.executor = e.executor;
        if (e.agent_session_id) model.agentSessionId = e.agent_session_id;
        if (e.step_run_id) model.stepRunId = e.step_run_id;
        const line = String(e.line == null ? '' : e.line);
        model.logLines.push(line);
        if (model.logLines.length > 5000) {
            model.logLines.splice(0, model.logLines.length - 5000);
        }
        if (!model.expanded) return;
        if (_isScriptStep(model)) {
            const pre = model.bodyEl && model.bodyEl.querySelector('pre.sa-log');
            if (pre) {
                if (pre.dataset.empty === '1') {
                    pre.textContent = '';
                    delete pre.dataset.empty;
                }
                pre.textContent += (pre.textContent ? '\n' : '') + line;
                _scrollDetailIfFollowing(model);
                scrollChatIfNearBottom();
            } else {
                _renderScriptDetail(model);
            }
        } else {
            _renderWorkflowFooter(model);
        }
    }

    function handle(e) {
        if (!e || !e.exec_id) return false;
        switch (e.type) {
            case 'session_start':
                onStart(e);
                return true;
            case 'session_progress':
                onProgress(e);
                return true;
            case 'agent_epoch_started':
                onEpochStarted(e);
                return true;
            case 'session_complete':
            case 'agent_run_settled':
                onComplete(e);
                return true;
            case 'session_error':
                onComplete({ ...e, status: e.status || 'failed' });
                return true;
            case 'workflow_step_log':
                onWorkflowLog(e);
                return true;
            case 'text':
                _updateOpenText(_liveModel(e.exec_id), 'text', e.content || '');
                return true;
            case 'thinking':
                _updateOpenText(_liveModel(e.exec_id), 'thinking', e.content || '');
                return true;
            case 'tool_use':
                _onToolUse(_liveModel(e.exec_id), e);
                return true;
            case 'tool_result':
                _onToolResult(_liveModel(e.exec_id), e);
                return true;
            case 'tool_output':
                _onToolOutput(_liveModel(e.exec_id), e);
                return true;
            default:
                return false;
        }
    }

    function beginSession(key, { keepModels = false } = {}) {
        _sessionKey = key;
        _seen = new Set();
        if (!keepModels) clear();
    }

    function clear() {
        MODELS.forEach(model => {
            if (model.cardEl && model.cardEl.parentNode) model.cardEl.remove();
        });
        MODELS.clear();
    }

    function reconcile() {
        for (const [execId, model] of [...MODELS.entries()]) {
            if (_seen.has(execId) || !isTerminalStatus(model.status)) continue;
            if (model.cardEl && model.cardEl.parentNode) model.cardEl.remove();
            MODELS.delete(execId);
        }
    }

    async function mountRunning() {
        const ws = currentWorkspace && currentWorkspace.uuid;
        const sid = currentSession && currentSession.session_id;
        if (!ws || !sid) return;
        try {
            const resp = await fetch(`/api/workspaces/${ws}/sessions/${sid}/executions`);
            if (!resp.ok) return;
            const data = await resp.json();
            // 拉取期间用户可能已切走：旧会话的执行记录不得挂到当前会话界面上
            if (!currentWorkspace || currentWorkspace.uuid !== ws) return;
            if (!currentSession || currentSession.session_id !== sid) return;
            (data.executions || []).forEach(log => {
                const meta = log.metadata || {};
                // 归一化旧数据：status 里可能残留 check/handoff 阶段值
                const norm = _normalizeStatus({ status: meta.status, phase: meta.phase });
                if (isTerminalStatus(norm.status)) return;
                let model = MODELS.get(log.exec_id);
                if (!model) {
                    model = _createModel(log.exec_id, {
                        task_summary: log.task || log.summary || '',
                        status: norm.status,
                        phase: norm.phase,
                        stats: log.stats || meta.stats,
                        epoch: meta.epoch || 0,
                        max_epochs: meta.max_epochs || 0,
                    });
                } else {
                    model.status = norm.status;
                    if (norm.phase) model.phase = norm.phase;
                    const stats = _statsFrom(log.stats || meta.stats);
                    if (stats) model.stats = stats;
                }
                _ensureCard(model, _liveContainer());
            });
            // 工作流对话：步骤不在 agent exec 日志里；刷新时按工作流 state
            // 恢复正在运行步骤的卡片，避免「刷新几次卡一会有一会没有」。
            const wfMeta = currentSession && currentSession.metadata;
            const wfId = wfMeta && wfMeta.workflow_panel && wfMeta.workflow_panel.workflow_id;
            if (wfId) {
                try {
                    const wfResp = await fetch(`/api/workspaces/${ws}/workflows/${wfId}`);
                    if (!currentSession || currentSession.session_id !== sid) return;
                    if (wfResp.ok) {
                        const detail = await wfResp.json();
                        const wf = detail.workflow || {};
                        const st = detail.state || {};
                        // 只给工作流当前对话补挂；旧结果会话不能拿当前 state 卡片
                        if (st.panel_session_id && st.panel_session_id !== sid) return;
                        (wf.steps || []).forEach((step, index) => {
                            const item = (st.items || {})[step.id];
                            if (!item || item.status === 'pending') return;
                            const executor = step.executor || item.executor || 'script';
                            const execId = item.exec_id || item.session_id || '';
                            if (!execId) return;
                            const status = _workflowStatus(item.status);
                            // 先前的 tool_use 占位卡（无 tool_result）直接接管/清理，避免出现两张卡
                            let model = _adoptPendingWorkflowCard(index + 1, execId);
                            // 历史已经渲染过同一会话的步骤卡：不要再补一张
                            if (_seen.has(execId)) return;
                            model = model || MODELS.get(execId);
                            const result = item.result || {};
                            const summary = item.summary || result.summary
                                || item.blocked_reason || item.error || '';
                            const artifacts = Array.isArray(result.artifacts)
                                ? result.artifacts.slice() : [];
                            if (!model) {
                                model = _createModel(execId, {
                                    task_summary: `第 ${index + 1} 步：${step.name}`,
                                    status,
                                    workflow_step: true,
                                    step_index: index + 1,
                                    step_name: step.name,
                                    executor,
                                    summary,
                                    error: item.error || '',
                                    blocked_reason: item.blocked_reason || '',
                                    artifacts,
                                    outputs: result.outputs || null,
                                    result_path: result.result_path || item.result_path || '',
                                    run_dir: item.run_dir || '',
                                    log_path: item.log_path || '',
                                    meta_path: item.meta_path || '',
                                    agent_session_id: executor !== 'script'
                                        ? (item.session_id || '') : '',
                                    step_run_id: item.run_id || '',
                                    outdated: !!item.outdated,
                                    stats: item.stats,
                                });
                            }
                            model.pending = false;
                            model.workflowStep = true;
                            model.stepIndex = index + 1;
                            model.stepName = step.name;
                            model.executor = executor;
                            model.status = status;
                            model.durationMs = Number(item.duration_ms) || model.durationMs || 0;
                            model.summary = summary;
                            model.errorText = item.error || '';
                            model.blockedReason = item.blocked_reason || '';
                            model.artifacts = artifacts;
                            if (result.outputs && typeof result.outputs === 'object') {
                                model.outputs = result.outputs;
                            }
                            model.resultPath = result.result_path || item.result_path || '';
                            model.runDir = item.run_dir || '';
                            model.logPath = item.log_path || '';
                            model.metaPath = item.meta_path || '';
                            model.agentSessionId = executor !== 'script'
                                ? (item.session_id || '') : '';
                            model.stepRunId = item.run_id || '';
                            model.outdated = !!item.outdated;
                            _deriveRunPaths(model);
                            const stats = _statsFrom(item.stats);
                            if (stats) model.stats = stats;
                            _ensureCard(model, _liveContainer());
                        });
                    }
                } catch (e) { /* ignore */ }
            }
        } catch (e) { /* 事件流 agent_start 会兜底建卡 */ }
    }

    async function alignAfterReconnect() {
        for (const model of MODELS.values()) {
            if (model.expanded && !isTerminalStatus(model.status)) {
                await _loadExecution(model);
            }
        }
    }

    return {
        beginSession,
        clear,
        reconcile,
        mountFromHistory,
        mountRunning,
        handle,
        toggle,
        onStart,
        onProgress,
        onEpochStarted,
        onComplete,
        alignAfterReconnect,
    };
})();

window.AgentCardStore = AgentCardStore;
