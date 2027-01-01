// ── 通用待答队列卡（新流程：工具线程原地挂起）──
// 依赖 chat.js / interaction-cards.js 的全局工具；数据来自
// GET /pending 快照与 SSE pending_update 事件。只展示队首 1/N。

const PendingCards = (() => {
    let snapshot = { pending: [], head_request_id: null, total: 0 };
    let currentSessionId = '';

    function root() {
        let el = document.getElementById('pending-cards-root');
        if (!el) {
            el = document.createElement('div');
            el.id = 'pending-cards-root';
            el.className = 'pending-cards-root';
            el.hidden = true;
            const area = document.querySelector('.chat-input-area');
            if (area && area.parentNode) area.parentNode.insertBefore(el, area);
            else document.body.appendChild(el);
        }
        return el;
    }

    function _hideLegacyCard(toolUseId) {
        if (!toolUseId) return;
        document.querySelectorAll('.ask-user-card[data-tool-use-id]').forEach(card => {
            if (card.dataset.toolUseId !== toolUseId) return;
            if (card.dataset.requestId) return;  // 待答队列自己渲染的卡
            const msg = card.closest('.message');
            (msg || card).classList.add('pending-superseded');
            // 旧卡被待答队列接管后不再参与「有未答卡片」门控，结算后也不复活
            card.removeAttribute('data-ask-pending');
        });
    }

    function _applySnapshot(snap) {
        const prevTotal = snapshot.total || 0;
        snapshot = {
            pending: Array.isArray(snap?.pending) ? snap.pending : [],
            head_request_id: snap?.head_request_id || null,
            total: Number(snap?.total || 0),
        };
        const ids = new Set(snapshot.pending.map(p => p.tool_use_id).filter(Boolean));
        for (const id of ids) _hideLegacyCard(id);
        render();
        if (prevTotal === 0 && snapshot.total > 0) {
            if (typeof updateComposerButtons === 'function') updateComposerButtons();
        } else if (snapshot.total === 0) {
            if (typeof updateComposerButtons === 'function') updateComposerButtons();
        }
    }

    function _renderQuestionCard(container, item, index, total) {
        const card = document.createElement('div');
        card.className = 'ask-user-card';
        card.dataset.askPending = '1';
        card.dataset.requestId = item.request_id;
        if (item.tool_use_id) card.dataset.toolUseId = item.tool_use_id;

        const title = document.createElement('div');
        title.className = 'ask-title';
        title.textContent = total > 1
            ? `💬 Agent 需要你的输入（${index + 1} / ${total}）`
            : '💬 Agent 需要你的输入';
        card.appendChild(title);

        const questions = item.questions || [];
        const questionBlocks = [];
        questions.forEach((q) => {
            const qBlock = document.createElement('div');
            qBlock.className = 'ask-question';
            const header = document.createElement('span');
            header.className = 'ask-header';
            header.textContent = q.header || '问题';
            qBlock.appendChild(header);
            const qText = document.createElement('div');
            qText.className = 'ask-question-text';
            qText.textContent = q.question || '';
            qBlock.appendChild(qText);

            const optionsDiv = document.createElement('div');
            optionsDiv.className = 'ask-options';
            const multi = !!q.multi_select;
            const selected = new Set();
            (q.options || []).forEach((opt, optIdx) => {
                const el = document.createElement('div');
                el.className = 'ask-option';
                el.dataset.optIdx = String(optIdx);
                const label = document.createElement('div');
                label.className = 'ask-option-label';
                label.textContent = opt.label || '';
                el.appendChild(label);
                const desc = document.createElement('div');
                desc.className = 'ask-option-desc';
                desc.textContent = opt.description || '';
                el.appendChild(desc);
                el.addEventListener('click', () => {
                    if (multi) {
                        if (selected.has(optIdx)) {
                            selected.delete(optIdx);
                            el.classList.remove('selected');
                        } else {
                            selected.add(optIdx);
                            el.classList.add('selected');
                        }
                    } else {
                        optionsDiv.querySelectorAll('.ask-option.selected')
                            .forEach(x => x.classList.remove('selected'));
                        selected.clear();
                        selected.add(optIdx);
                        el.classList.add('selected');
                    }
                    controls.update();
                });
                optionsDiv.appendChild(el);
            });
            qBlock.appendChild(optionsDiv);

            const otherDiv = document.createElement('div');
            otherDiv.className = 'ask-option ask-other';
            const otherLabel = document.createElement('div');
            otherLabel.className = 'ask-option-label';
            otherLabel.textContent = '其他';
            otherDiv.appendChild(otherLabel);
            const otherInput = document.createElement('input');
            otherInput.type = 'text';
            otherInput.className = 'ask-other-input';
            otherInput.placeholder = '输入自定义答案...';
            otherDiv.appendChild(otherInput);
            otherInput.addEventListener('focus', () => {
                optionsDiv.querySelectorAll('.ask-option.selected')
                    .forEach(x => x.classList.remove('selected'));
                selected.clear();
                otherDiv.classList.add('selected');
                controls.update();
            });
            otherInput.addEventListener('input', () => {
                if (otherInput.value) otherDiv.classList.add('selected');
                controls.update();
            });
            qBlock.appendChild(otherDiv);

            const st = {
                q,
                selected,
                otherInput,
                value() {
                    const selectedLabels = [...selected]
                        .map(i => q.options[i]?.label || '')
                        .filter(Boolean);
                    if (selectedLabels.length > 0) {
                        return { selected: selectedLabels, custom: '' };
                    }
                    return { selected: [], custom: otherInput.value.trim() };
                },
            };
            questionBlocks.push(st);
            card.appendChild(qBlock);
        });

        const submitBtn = document.createElement('button');
        submitBtn.className = 'btn btn-primary ask-submit';
        submitBtn.textContent = '提交';
        submitBtn.disabled = true;
        card.appendChild(submitBtn);

        const controls = {
            update() {
                const ready = questionBlocks.every(st => {
                    const v = st.value();
                    return v.custom || v.selected.length > 0;
                });
                submitBtn.disabled = !ready;
            },
        };

        submitBtn.addEventListener('click', async () => {
            const answers = questionBlocks.map((st, qIdx) => ({
                id: qIdx, ...st.value(),
            }));
            await submitResolve(item, { answers }, card, submitBtn);
        });
        container.appendChild(card);
    }

    function _renderApprovalCard(container, item, index, total) {
        const q = (item.questions || [])[0] || {};
        const intent = q.intent || {};
        const card = document.createElement('div');
        card.className = 'approval-card ask-user-card';
        card.dataset.askPending = '1';
        card.dataset.requestId = item.request_id;
        card.dataset.deadline = String(item.deadline_ts || intent.deadline_ts || 0);
        if (item.tool_use_id) card.dataset.toolUseId = item.tool_use_id;

        const title = document.createElement('div');
        title.className = 'ask-title';
        title.textContent = total > 1
            ? `🛡️ 命令审批（${index + 1} / ${total}）`
            : '🛡️ 命令审批';
        card.appendChild(title);

        const body = document.createElement('div');
        body.className = 'approval-body';
        body.innerHTML = renderMarkdownWithLinks(q.question || '');
        card.appendChild(body);

        const countdown = document.createElement('div');
        countdown.className = 'approval-countdown';
        card.appendChild(countdown);
        const deadline = item.deadline_ts || intent.deadline_ts || 0;
        if (deadline) {
            const tick = () => {
                const remain = deadline * 1000 - Date.now();
                if (remain <= 0) {
                    countdown.textContent = '已超时，等待结算…';
                    countdown.classList.add('expired');
                    card.querySelectorAll('button').forEach(b => { b.disabled = true; });
                } else {
                    const sec = Math.ceil(remain / 1000);
                    countdown.textContent = sec >= 60
                        ? `剩余 ${Math.floor(sec / 60)} 分 ${sec % 60} 秒`
                        : `剩余 ${sec} 秒`;
                }
            };
            tick();
            const timer = setInterval(() => {
                if (!document.body.contains(card)) { clearInterval(timer); return; }
                if (card.classList.contains('submitted')) { clearInterval(timer); return; }
                tick();
            }, 1000);
        }

        const actions = document.createElement('div');
        actions.className = 'approval-actions';
        const sessionOnly = intent.sessionOnly === true;
        const options = [
            { decision: 'approve', label: intent.approve || '允许本次会话',
              desc: '本会话内相同操作不再询问', cls: 'btn-primary' },
            { decision: 'remember', label: intent.always || '一直允许（此类操作）',
              desc: sessionOnly ? '本会话内放行该类操作（不写入持久规则）' : '写入工作区规则，重启后仍生效',
              cls: 'btn-secondary', hidden: intent.remember === false },
            { decision: 'deny', label: intent.reject || '拒绝',
              desc: '仅拦截本次，Agent 可换方案', cls: 'btn-secondary' },
            { decision: 'abort', label: intent.abort || '终止任务',
              desc: '结束当前任务，不再自动继续', cls: 'btn-danger' },
        ].filter(o => !o.hidden);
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
                if (card.classList.contains('submitted')) return;
                if (opt.decision === 'abort' && !confirm('终止当前任务？本回合将结束，不再自动继续。')) return;
                submitResolve(item, { decision: opt.decision }, card, btn);
            });
            actions.appendChild(btn);
        });
        card.appendChild(actions);
        container.appendChild(card);
    }

    async function submitResolve(item, body, card, btn) {
        if (!currentSession) return;
        const workspaceUuid = currentWorkspace.uuid;
        const sessionId = currentSession.session_id;
        card.classList.add('submitted');
        card.querySelectorAll('button').forEach(b => { b.disabled = true; });
        if (btn) btn.textContent = '提交中...';
        isSending = true;
        updateComposerButtons();
        try {
            const response = await fetch(
                `/api/workspaces/${workspaceUuid}/sessions/${sessionId}/pending/${encodeURIComponent(item.request_id)}/resolve`,
                {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body),
                }
            );
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                const detail = data.detail;
                const code = detail && detail.code;
                if (response.status === 409 || code === 'already_handled' || code === 'expired') {
                    showToast('该卡片已被处理或已失效');
                    await refresh(sessionId);
                    return;
                }
                throw new Error((detail && (detail.message || detail)) || `HTTP ${response.status}`);
            }
            // ack：主动重拉队列快照（SSE 断线也能推进到下一条），再刷新运行态
            if (isActiveSession(sessionId)) {
                await refresh(sessionId);
                await refreshSessionStatus(sessionId).catch(() => {});
            }
        } catch (error) {
            console.error('Failed to resolve pending:', error);
            card.classList.remove('submitted');
            card.querySelectorAll('button').forEach(b => { b.disabled = false; });
            if (btn) btn.textContent = '提交失败';
            showToast('提交失败: ' + error.message);
        } finally {
            if (isActiveSession(sessionId)) {
                isSending = false;
                updateComposerButtons();
            }
        }
    }

    function render() {
        const el = root();
        el.innerHTML = '';
        const headId = snapshot.head_request_id;
        const head = snapshot.pending.find(p => p.request_id === headId)
            || snapshot.pending[0];
        if (!head) {
            el.hidden = true;
            return;
        }
        el.hidden = false;
        const idx = snapshot.pending.findIndex(p => p.request_id === head.request_id);
        const total = snapshot.total || snapshot.pending.length;
        if (head.kind === 'approval') {
            _renderApprovalCard(el, head, idx, total);
        } else {
            _renderQuestionCard(el, head, idx, total);
        }
    }

    async function refresh(sessionId) {
        if (!currentWorkspace || !sessionId) return;
        if (currentSessionId && currentSessionId !== sessionId) {
            // 切会话：先清空旧卡，避免短暂显示上一个会话的待答
            _applySnapshot({ pending: [], head_request_id: null, total: 0 });
        }
        currentSessionId = sessionId;
        try {
            const resp = await fetch(
                `/api/workspaces/${currentWorkspace.uuid}/sessions/${sessionId}/pending`
            );
            if (!resp.ok) return;
            const data = await resp.json();
            if (!currentSession || currentSession.session_id !== sessionId) return;
            _applySnapshot(data);
        } catch (e) {
            console.debug('Failed to refresh pending snapshot', e);
        }
    }

    function onBusEvent(e) {
        if (!e || e.type !== 'pending_update') return false;
        if (!currentSession || e.session_id !== currentSession.session_id) return true;
        _applySnapshot(e);
        return true;
    }

    function hasPending() {
        return !!(snapshot.total > 0);
    }

    function clear() {
        currentSessionId = '';
        _applySnapshot({ pending: [], head_request_id: null, total: 0 });
    }

    return { refresh, onBusEvent, hasPending, clear, applySnapshot: _applySnapshot };
})();

window.PendingCards = PendingCards;
