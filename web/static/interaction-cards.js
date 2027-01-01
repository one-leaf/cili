// ── 提问卡与审批卡渲染/提交（共享 ask-user/answers 管道）──
// 依赖 chat.js 的渲染容器与 sse/发送工具；hasPendingAskUser 亦供 app.js 使用。

function hasPendingAskUser() {
    return !!document.querySelector('.ask-user-card[data-ask-pending="1"]');
}

function settleAskUserCard(card) {
    if (card) card.removeAttribute('data-ask-pending');
}

// 渲染 AskUser 问题卡片
function renderAskUserQuestions(container, input, toolUseId) {
    const questions = input.questions || [];
    if (!questions.length) return;

    const card = document.createElement('div');
    card.className = 'ask-user-card';
    card.dataset.askPending = '1';
    if (toolUseId) card.dataset.toolUseId = toolUseId;

    const title = document.createElement('div');
    title.className = 'ask-title';
    title.textContent = '💬 Agent 需要你的输入';
    card.appendChild(title);

    // 每个问题一个区块
    const answers = {};  // question text → answer
    const questionBlocks = [];

    questions.forEach((q, idx) => {
        const qBlock = document.createElement('div');
        qBlock.className = 'ask-question';

        const header = document.createElement('span');
        header.className = 'ask-header';
        header.textContent = q.header || `问题 ${idx + 1}`;
        qBlock.appendChild(header);

        const qText = document.createElement('div');
        qText.className = 'ask-question-text';
        qText.textContent = q.question;
        qBlock.appendChild(qText);

        const optionsDiv = document.createElement('div');
        optionsDiv.className = 'ask-options';

        const multiSelect = q.multi_select || false;
        let selectedOptions = new Set();

        (q.options || []).forEach((opt, optIdx) => {
            const optEl = document.createElement('div');
            optEl.className = 'ask-option';
            optEl.dataset.optIdx = optIdx;

            const label = document.createElement('div');
            label.className = 'ask-option-label';
            label.textContent = opt.label;
            optEl.appendChild(label);

            const desc = document.createElement('div');
            desc.className = 'ask-option-desc';
            desc.textContent = opt.description;
            optEl.appendChild(desc);

            optEl.addEventListener('click', () => {
                if (multiSelect) {
                    if (selectedOptions.has(optIdx)) {
                        selectedOptions.delete(optIdx);
                        optEl.classList.remove('selected');
                    } else {
                        selectedOptions.add(optIdx);
                        optEl.classList.add('selected');
                    }
                } else {
                    // 单选：清除同问题的其他选项
                    optionsDiv.querySelectorAll('.ask-option.selected').forEach(el => el.classList.remove('selected'));
                    selectedOptions.clear();
                    selectedOptions.add(optIdx);
                    optEl.classList.add('selected');
                }
                // 更新答案
                const selectedLabels = [...selectedOptions].map(i => q.options[i].label);
                answers[q.question] = multiSelect ? selectedLabels.join(', ') : (selectedLabels[0] || '');
                updateSubmitBtn();
            });

            optionsDiv.appendChild(optEl);
        });

        // "Other" 自由输入
        const otherDiv = document.createElement('div');
        otherDiv.className = 'ask-option ask-other';
        otherDiv.innerHTML = '<div class="ask-option-label">其他</div>';
        const otherInput = document.createElement('input');
        otherInput.type = 'text';
        otherInput.className = 'ask-other-input';
        otherInput.placeholder = '输入自定义答案...';
        otherDiv.appendChild(otherInput);

        otherInput.addEventListener('focus', () => {
            // 清除选项选择
            optionsDiv.querySelectorAll('.ask-option.selected').forEach(el => el.classList.remove('selected'));
            selectedOptions.clear();
            otherDiv.classList.add('selected');
        });
        otherInput.addEventListener('input', () => {
            answers[q.question] = otherInput.value;
            updateSubmitBtn();
        });
        otherInput.addEventListener('blur', () => {
            if (!otherInput.value) {
                otherDiv.classList.remove('selected');
            }
        });

        qBlock.appendChild(optionsDiv);
        qBlock.appendChild(otherDiv);
        card.appendChild(qBlock);
        questionBlocks.push({ qBlock, otherInput });
    });

    // 提交按钮
    const submitBtn = document.createElement('button');
    submitBtn.className = 'btn btn-primary ask-submit';
    submitBtn.textContent = '提交';
    submitBtn.disabled = true;

    function updateSubmitBtn() {
        // 所有问题都有答案时启用
        const allAnswered = questions.every(q => {
            const a = answers[q.question];
            return a && a.trim() !== '';
        });
        submitBtn.disabled = !allAnswered;
    }

    function formatAnswers() {
        const parts = [];
        questions.forEach((q, idx) => {
            const answer = answers[q.question] || '';
            const otherInput = questionBlocks[idx]?.otherInput;
            const display = answer || (otherInput?.value || '');
            parts.push(`${q.question} ${display}`);
        });
        return parts.join('\n');
    }

    submitBtn.addEventListener('click', async () => {
        if (isSending) return;
        const answer = formatAnswers();
        if (!answer.trim()) return;

        const workspaceUuid = currentWorkspace.uuid;
        const sessionId = currentSession.session_id;
        submitBtn.textContent = '提交中...';
        submitBtn.disabled = true;
        isSending = true;
        updateComposerButtons();

        try {
            const response = await fetch(
                `/api/workspaces/${workspaceUuid}/sessions/${sessionId}/ask-user/answers`,
                {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ tool_use_id: toolUseId, answer })
                }
            );
            const data = await response.json().catch(() => ({}));
            if (!response.ok || data.accepted === false) {
                const detail = data.detail;
                const code = detail && detail.code;
                if (code === 'busy' || code === 'already_handled' || code === 'expired') {
                    // 多页面先答先得：其他页面已结算/正在结算，本页关闭卡片
                    submitBtn.textContent = code === 'expired' ? '已超时'
                        : (code === 'busy' ? '其他页面处理中' : '已被其他页面处理');
                    submitBtn.disabled = true;
                    settleAskUserCard(card);
                    card.querySelectorAll('.ask-option').forEach(el => el.style.pointerEvents = 'none');
                    card.querySelectorAll('input').forEach(el => el.disabled = true);
                    if (isActiveSession(sessionId)) {
                        showToast(code === 'busy' ? '会话正在处理其他操作'
                            : (code === 'expired' ? '该问题已超时' : '该问题已被其他页面回答'));
                        await loadSession(sessionId);
                    }
                    return;
                }
                throw new Error((detail && (detail.message || detail)) || `HTTP ${response.status}`);
            }

            // ack：标记卡片为已提交；后续输出与卡片关闭都走全局事件流
            submitBtn.textContent = '✓ 已提交';
            submitBtn.classList.add('ask-submitted');
            submitBtn.disabled = true;
            settleAskUserCard(card);
            card.querySelectorAll('.ask-option').forEach(el => el.style.pointerEvents = 'none');
            card.querySelectorAll('input').forEach(el => el.disabled = true);
            if (isActiveSession(sessionId)) {
                sessionRunning = true;
                updateComposerButtons();
                await refreshSessionStatus(sessionId);
            }
        } catch (error) {
            console.error('Failed to submit answer:', error);
            submitBtn.textContent = '提交失败';
            submitBtn.disabled = false;
            if (isActiveSession(sessionId)) {
                showToast('提交答案失败: ' + error.message);
            }
        } finally {
            // 只复位本会话的状态：期间切走时由新会话的 loadSession 重置
            if (isActiveSession(sessionId)) {
                isSending = false;
                isStopping = false;
                updateComposerButtons();
            }
        }
    });

    card.appendChild(submitBtn);
    container.appendChild(card);
    // 提问卡是阻塞交互：强制回底，别让用户错过要回答的问题。
    // 卡片若挂在已脱离文档的旧会话容器里（用户已切走），不能动当前视图。
    if (chatMessages.contains(container)) scrollChatIfNearBottom(true);
    // 新卡片出现即刷新推荐按钮门控（历史加载/实时推送共用本函数）
    if (typeof updateComposerButtons === 'function') updateComposerButtons();
}

// ── 审批卡（与提问卡分开渲染，共享 ask-user/answers 管道） ──

function isApprovalInput(input) {
    const q = input && input.questions && input.questions[0];
    return !!(q && q.intent && q.intent.kind === 'approval');
}

// 倒计时：单个全局定时器，扫描带 data-deadline 的卡片
setInterval(() => {
    document.querySelectorAll('.approval-card[data-deadline]').forEach(card => {
        const deadline = parseInt(card.dataset.deadline, 10) || 0;
        const el = card.querySelector('.approval-countdown');
        if (!el) return;
        if (!deadline) { el.textContent = ''; return; }
        const remain = deadline * 1000 - Date.now();
        if (remain <= 0) {
            el.textContent = '已超时，等待结算…';
            el.classList.add('expired');
            card.querySelectorAll('button').forEach(b => { b.disabled = true; });
        } else if (!card.classList.contains('submitted')) {
            const sec = Math.ceil(remain / 1000);
            el.textContent = sec >= 60
                ? `剩余 ${Math.floor(sec / 60)} 分 ${sec % 60} 秒`
                : `剩余 ${sec} 秒`;
        }
    });
}, 1000);

function renderApprovalCard(container, input, toolUseId) {
    const q = (input.questions || [])[0] || {};
    const intent = q.intent || {};
    const card = document.createElement('div');
    card.className = 'approval-card ask-user-card';
    card.dataset.askPending = '1';
    card.dataset.deadline = String(intent.deadline_ts || 0);
    if (toolUseId) card.dataset.toolUseId = toolUseId;

    const title = document.createElement('div');
    title.className = 'ask-title';
    title.textContent = '🛡️ 命令审批';
    card.appendChild(title);

    const body = document.createElement('div');
    body.className = 'approval-body';
    body.innerHTML = renderMarkdownWithLinks(q.question || '');
    card.appendChild(body);

    const countdown = document.createElement('div');
    countdown.className = 'approval-countdown';
    card.appendChild(countdown);

    const actions = document.createElement('div');
    actions.className = 'approval-actions';

    const sessionOnly = intent.sessionOnly === true;
    const options = [
        {decision: 'approve', label: intent.approve || '允许本次会话', desc: '本会话内相同操作不再询问', cls: 'btn-primary'},
        {decision: 'remember', label: intent.always || '一直允许（此类操作）',
         desc: sessionOnly ? '本会话内放行该类操作（不写入持久规则）' : '写入工作区规则，重启后仍生效',
         cls: 'btn-secondary'},
        {decision: 'deny', label: intent.reject || '拒绝', desc: '仅拦截本次，Agent 可换方案', cls: 'btn-secondary'},
        {decision: 'abort', label: intent.abort || '终止任务', desc: '结束当前任务，不再自动继续', cls: 'btn-danger'},
    ].filter(opt => opt.decision !== 'remember' || intent.remember !== false);
    options.forEach(opt => {
        const btn = document.createElement('button');
        btn.className = `btn ${opt.cls} approval-btn`;
        btn.dataset.decision = opt.decision;

        const label = document.createElement('span');
        label.className = 'approval-btn-label';
        label.textContent = opt.label;
        btn.appendChild(label);

        const desc = document.createElement('span');
        desc.className = 'approval-btn-desc';
        desc.textContent = opt.desc;
        btn.appendChild(desc);

        btn.addEventListener('click', () => {
            if (card.classList.contains('submitted') || isSending) return;
            if (opt.decision === 'abort' && !confirm('终止当前任务？本回合将结束，不再自动继续。')) return;
            submitApprovalDecision(toolUseId, opt.decision, card);
        });
        actions.appendChild(btn);
    });
    card.appendChild(actions);

    container.appendChild(card);
    // 审批卡是阻塞交互：强制回底，别让用户错过待批操作。
    // 卡片若挂在已脱离文档的旧会话容器里（用户已切走），不能动当前视图。
    if (chatMessages.contains(container)) scrollChatIfNearBottom(true);
    if (typeof updateComposerButtons === 'function') updateComposerButtons();
}

async function submitApprovalDecision(toolUseId, decision, card) {
    if (!currentSession) return;
    const workspaceUuid = currentWorkspace.uuid;
    const sessionId = currentSession.session_id;
    card.classList.add('submitted');
    card.querySelectorAll('button').forEach(b => { b.disabled = true; });
    const countdown = card.querySelector('.approval-countdown');
    if (countdown && !countdown.classList.contains('expired')) {
        countdown.textContent = '已提交…';
    }

    isSending = true;
    sessionRunning = true;
    updateComposerButtons();

    try {
        const response = await fetch(
            `/api/workspaces/${workspaceUuid}/sessions/${sessionId}/ask-user/answers`,
            {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({tool_use_id: toolUseId, decision}),
            }
        );
        const data = await response.json().catch(() => ({}));
        if (!response.ok || data.accepted === false) {
            const detail = data.detail;
            const code = detail && detail.code;
            if (code === 'busy' || code === 'already_handled' || code === 'expired') {
                // 多页面先答先得：其他页面已结算/正在结算，本页关闭卡片
                if (code === 'expired') {
                    countdown.textContent = '已超时，已按拒绝处理';
                    card.classList.add('aborted');
                } else {
                    countdown.textContent = code === 'busy' ? '其他页面处理中' : '已被其他页面处理';
                }
                if (isActiveSession(sessionId)) {
                    showToast(code === 'busy' ? '会话正在处理其他操作'
                        : (code === 'expired' ? '该审批已超时' : '该审批已被其他页面处理'));
                    await loadSession(sessionId);
                }
                return;
            }
            throw new Error((detail && (detail.message || detail)) || `HTTP ${response.status}`);
        }
        if (decision === 'abort') {
            countdown.textContent = '已终止任务';
            card.classList.add('aborted');
        }
        // ack：后续输出与关闭事件都走全局事件流；运行状态以 /status 为准
        if (isActiveSession(sessionId)) {
            await refreshSessionStatus(sessionId);
        }
    } catch (error) {
        console.error('Failed to submit approval decision:', error);
        countdown.textContent = '提交失败，请重试';
        card.classList.remove('submitted');
        card.querySelectorAll('button').forEach(b => { b.disabled = false; });
        if (isActiveSession(sessionId)) {
            showToast('提交审批失败: ' + error.message);
        }
    } finally {
        // 只复位本会话的状态：期间切走时由新会话的 loadSession 重置
        if (isActiveSession(sessionId)) {
            isSending = false;
            isStopping = false;
            updateComposerButtons();
        }
    }
}

// ── 工作流运行表单卡（AskUser 占位管道，kind=workflow_inputs） ──

function renderWorkflowInputForm(container, info, toolUseId) {
    const pane = window.WorkflowPane;
    if (!info || !info.workflow_id || !pane) return;
    const fields = pane.inputFields(info.input_schema || {});
    if (!fields.length) return;
    const savedSecretKeys = Array.isArray(info.saved_secret_keys)
        ? info.saved_secret_keys : [];

    const card = document.createElement('div');
    card.className = 'ask-user-card workflow-input-card';
    card.dataset.askPending = '1';
    if (toolUseId) card.dataset.toolUseId = toolUseId;

    const title = document.createElement('div');
    title.className = 'ask-title';
    title.textContent = `▶ 运行工作流「${info.workflow_name || info.workflow_id}」`;
    card.appendChild(title);

    const hint = document.createElement('div');
    hint.className = 'wf-edit-hint';
    hint.textContent = '请填写运行参数；敏感参数只保存在本机工作流运行配置，不会写入对话记录。';
    card.appendChild(hint);

    const form = document.createElement('div');
    form.className = 'wf-run-form';
    form.innerHTML = fields.map((f) => pane.renderRunField(
        f, info.values || {}, savedSecretKeys)).join('');
    card.appendChild(form);

    const status = document.createElement('span');
    status.className = 'wf-edit-status';
    const actions = document.createElement('div');
    actions.className = 'wf-run-actions';
    const submitBtn = document.createElement('button');
    submitBtn.type = 'button';
    submitBtn.className = 'btn btn-primary ask-submit';
    submitBtn.textContent = '开始运行';
    actions.appendChild(status);
    actions.appendChild(submitBtn);
    card.appendChild(actions);

    submitBtn.addEventListener('click', async () => {
        if (isSending || !currentSession) return;
        const workspaceUuid = currentWorkspace.uuid;
        const sessionId = currentSession.session_id;
        let collected;
        try {
            collected = pane.collectRunForm(card, fields, savedSecretKeys);
        } catch (error) {
            status.textContent = error.message;
            return;
        }
        const payload = { tool_use_id: toolUseId, inputs: collected.values };
        if (collected.clearSecrets.length) {
            payload.clear_secrets = collected.clearSecrets;
        }

        status.textContent = '';
        submitBtn.textContent = '提交中...';
        submitBtn.disabled = true;
        isSending = true;
        updateComposerButtons();

        try {
            const response = await fetch(
                `/api/workspaces/${workspaceUuid}/sessions/${sessionId}/ask-user/answers`,
                {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload),
                }
            );
            const data = await response.json().catch(() => ({}));
            if (!response.ok || data.accepted === false) {
                const detail = data.detail;
                const code = detail && detail.code;
                if (code === 'busy' || code === 'already_handled' || code === 'expired') {
                    submitBtn.textContent = code === 'expired' ? '已超时'
                        : (code === 'busy' ? '其他页面处理中' : '已被其他页面处理');
                    submitBtn.disabled = true;
                    settleAskUserCard(card);
                    card.querySelectorAll('input,select,textarea').forEach(el => { el.disabled = true; });
                    if (isActiveSession(sessionId)) {
                        showToast(code === 'busy' ? '会话正在处理其他操作'
                            : (code === 'expired' ? '该运行表单已超时' : '该运行表单已被其他页面提交'));
                        await loadSession(sessionId);
                    }
                    return;
                }
                throw new Error((detail && (detail.message || detail)) || `HTTP ${response.status}`);
            }

            submitBtn.textContent = '✓ 已提交';
            submitBtn.classList.add('ask-submitted');
            submitBtn.disabled = true;
            settleAskUserCard(card);
            card.querySelectorAll('input,select,textarea').forEach(el => { el.disabled = true; });
            if (isActiveSession(sessionId)) {
                sessionRunning = true;
                updateComposerButtons();
                // 刷新失败不能落进 catch 把已成功的提交显示成失败
                refreshSessionStatus(sessionId).catch(() => {});
            }
        } catch (error) {
            console.error('Failed to submit workflow inputs:', error);
            status.textContent = error.message;
            submitBtn.textContent = '开始运行';
            submitBtn.disabled = false;
            if (isActiveSession(sessionId)) {
                showToast('提交运行参数失败: ' + error.message);
            }
        } finally {
            if (isActiveSession(sessionId)) {
                isSending = false;
                isStopping = false;
                updateComposerButtons();
            }
        }
    });

    container.appendChild(card);
    if (chatMessages.contains(container)) scrollChatIfNearBottom(true);
    if (typeof updateComposerButtons === 'function') updateComposerButtons();
}

function renderWorkflowFormSettled(container, meta) {
    const info = (meta && meta.workflow_inputs) || {};
    const settled = document.createElement('div');
    settled.className = 'approval-settled';
    const started = !!(meta && meta.workflow_link);
    settled.textContent = started
        ? `▶ 已提交运行参数（工作流「${info.workflow_name || info.workflow_id || ''}」已开始运行）`
        : '▶ 已提交答复';
    container.appendChild(settled);
    if (started) appendWorkflowLink(container, meta.workflow_link);
}

// ── 新流程 ask_user 历史问答卡（真实 tool_use + tool_result，无合成占位） ──
function renderAskUserQACard(container, input, answerText) {
    const questions = (input && input.questions) || [];
    if (!questions.length) return;
    const card = document.createElement('div');
    card.className = 'ask-user-card ask-user-answered';
    const title = document.createElement('div');
    title.className = 'ask-title';
    title.textContent = '💬 提问与回答';
    card.appendChild(title);
    const answer = String(answerText || '').trim();
    const lines = answer.split('\n').filter(Boolean);
    questions.forEach((q, idx) => {
        const qBlock = document.createElement('div');
        qBlock.className = 'ask-question';
        const qText = document.createElement('div');
        qText.className = 'ask-question-text';
        qText.textContent = q.question || '';
        qBlock.appendChild(qText);
        const aText = document.createElement('div');
        aText.className = 'ask-answer-text';
        aText.style.cssText = 'margin-top:6px;font-size:13px;white-space:pre-wrap;';
        let ans = '';
        if (questions.length > 1 && lines[idx]) {
            const prefix = `${q.question || ''} `;
            ans = lines[idx].startsWith(prefix) ? lines[idx].slice(prefix.length) : lines[idx];
        } else if (questions.length === 1) {
            const prefix = `${q.question || ''} `;
            ans = answer.startsWith(prefix) ? answer.slice(prefix.length) : answer;
        }
        aText.textContent = ans || answer;
        qBlock.appendChild(aText);
        card.appendChild(qBlock);
    });
    container.appendChild(card);
}
