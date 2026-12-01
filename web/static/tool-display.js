// ── tool-display.js ── 工具调用/结果的展示层
// 把工具名与参数翻译成「动作 + 对象」的一行摘要，供历史渲染、实时流、
// 分享页共用。只做确定性格式化，不调用模型；未知工具回退到参数预览。

(function () {
    'use strict';

    const MAX_DETAIL = 120;
    const MAX_ARGS_CHARS = 20000;

    function text(v) {
        return typeof v === 'string' ? v.trim() : '';
    }

    function isNum(v) {
        return typeof v === 'number' && isFinite(v);
    }

    function clip(s, n) {
        s = String(s == null ? '' : s).replace(/\s+/g, ' ').trim();
        if (!s) return '';
        const limit = n || MAX_DETAIL;
        return s.length > limit ? s.slice(0, limit - 1) + '…' : s;
    }

    function join(...parts) {
        return parts.filter(Boolean).join(' · ');
    }

    // 各工具的调用摘要：返回 { icon, label, detail }
    const CALLS = {
        read(i = {}) {
            const extra = [];
            if (i.pages) {
                extra.push(`第 ${i.pages} 页`);
            } else if (i.offset && i.limit) {
                extra.push(`第 ${i.offset}-${i.offset + i.limit - 1} 行`);
            } else if (i.offset) {
                extra.push(`从第 ${i.offset} 行`);
            } else if (i.limit) {
                extra.push(`${i.limit} 行`);
            }
            return { icon: '→', label: '读取', detail: join(text(i.file_path), extra.join('，')) };
        },
        write(i = {}) {
            return { icon: '←', label: '写入', detail: text(i.file_path) };
        },
        edit(i = {}) {
            return { icon: '✎', label: '编辑', detail: text(i.file_path) };
        },
        bash(i = {}) {
            return { icon: '$', label: '执行命令', detail: clip(text(i.command) || text(i.description)) };
        },
        pwsh(i = {}) {
            return { icon: '$', label: '执行 PowerShell', detail: clip(text(i.command)) };
        },
        python(i = {}) {
            const action = text(i.action) || 'execute';
            if (action === 'execute' || action === 'execute_file') {
                return { icon: '>', label: '运行 Python', detail: clip(text(i.code) || text(i.script_file) || text(i.file_path)) };
            }
            return { icon: '>', label: 'Python', detail: join(action, text(i.task_id)) };
        },
        grep(i = {}) {
            const pattern = text(i.pattern);
            return {
                icon: '⌕',
                label: '搜索',
                detail: join(pattern ? `"${pattern}"` : '', text(i.path) || text(i.glob)),
            };
        },
        glob(i = {}) {
            return { icon: '⌕', label: '查找文件', detail: join(text(i.pattern), text(i.path)) };
        },
        web_search(i = {}) {
            return { icon: '◎', label: '联网搜索', detail: clip(text(i.query)) };
        },
        deepseek_web_search(i = {}) {
            return { icon: '◎', label: '联网搜索', detail: clip(text(i.query)) };
        },
        deepseek_read_url(i = {}) {
            return { icon: '◎', label: '读取网页', detail: clip(text(i.url)) };
        },
        browser(i = {}) {
            return { icon: '◫', label: '浏览器', detail: join(text(i.action), clip(text(i.url))) };
        },
        skill(i = {}) {
            return { icon: '✦', label: '技能', detail: join(text(i.skill_id), text(i.query)) };
        },
        agent(i = {}) {
            const action = text(i.action) || 'spawn';
            if (action === 'spawn') return { icon: '◈', label: '子代理', detail: clip(text(i.task)) };
            return { icon: '◈', label: '子代理', detail: join(action, text(i.agent_id)) };
        },
        workflow(i = {}) {
            return { icon: '◈', label: '工作流', detail: join(text(i.action), text(i.name) || text(i.workflow_id)) };
        },
        workflow_agent(i = {}) {
            return { icon: '◈', label: '工作流步骤', detail: clip(text(i.task)) };
        },
        todo_write(i = {}) {
            const n = Array.isArray(i.todos) ? i.todos.length : 0;
            return { icon: '#', label: '更新任务清单', detail: n ? `${n} 项` : '' };
        },
        ask_user(i = {}) {
            const n = Array.isArray(i.questions) ? i.questions.length : 0;
            return { icon: '?', label: '询问用户', detail: n ? `${n} 个问题` : '' };
        },
        memory(i = {}) {
            return { icon: '✦', label: '记忆', detail: join(text(i.action), text(i.name)) };
        },
        mail(i = {}) {
            return { icon: '✉', label: '邮件', detail: join(text(i.action), text(i.to), text(i.uid)) };
        },
        cron(i = {}) {
            return { icon: '◷', label: '定时任务', detail: join(text(i.action), text(i.name)) };
        },
        message_bus(i = {}) {
            return { icon: '⇄', label: '会话消息', detail: join(text(i.action), text(i.to_session) || text(i.to_agent)) };
        },
        clock(i = {}) {
            return { icon: '◷', label: '等待', detail: i.seconds ? `${i.seconds} 秒` : text(i.action) };
        },
        latex(i = {}) {
            return { icon: '⌗', label: 'LaTeX', detail: join(text(i.action), text(i.tex_file)) };
        },
        pdf2markdown(i = {}) {
            return { icon: '⇩', label: '转换 PDF', detail: text(i.file_path) };
        },
        office2pdf(i = {}) {
            return { icon: '⇩', label: '转换 Office', detail: join(text(i.action), text(i.file_path)) };
        },
        send_user_file(i = {}) {
            const n = Array.isArray(i.paths) ? i.paths.length : 0;
            return { icon: '⇧', label: '交付文件', detail: join(n ? `${n} 个` : '', clip(text(i.note), 40)) };
        },
        send_notification(i = {}) {
            return { icon: '🔔', label: '通知', detail: clip(text(i.title)) };
        },
        read_tool_result(i = {}) {
            return { icon: '→', label: '读取工具输出', detail: text(i.tool_use_id) };
        },
        session_search(i = {}) {
            return { icon: '⌕', label: '搜索历史会话', detail: clip(text(i.query)) };
        },
        tool_search(i = {}) {
            return { icon: '⌕', label: '搜索工具', detail: clip(text(i.query)) };
        },
        temp(i = {}) {
            return { icon: '⌗', label: '临时文件', detail: join(text(i.action), text(i.name)) };
        },
        mcp(i = {}) {
            return { icon: '⚙', label: 'MCP', detail: join(text(i.server), text(i.action)) };
        },
        textbook_find(i = {}) {
            return {
                icon: '▤',
                label: '查找教材',
                detail: clip(join(text(i.stage), text(i.subject), text(i.grade), text(i.edition), text(i.volume), text(i.keyword))),
            };
        },
        textbook_search(i = {}) {
            return { icon: '▤', label: '搜索教材', detail: clip(text(i.query)) };
        },
        textbook_read(i = {}) {
            return { icon: '▤', label: '读取教材', detail: join(text(i.book), text(i.chapter)) };
        },
        textbook_outline(i = {}) {
            return { icon: '▤', label: '教材目录', detail: join(text(i.book), text(i.chapter)) };
        },
    };

    // 未知工具的参数预览：只取原始类型字段，避免把大对象塞进标题。
    function primitiveArgs(input) {
        if (typeof input === 'string') return clip(input);
        if (!input || typeof input !== 'object' || Array.isArray(input)) return '';
        const pairs = [];
        for (const [key, value] of Object.entries(input)) {
            if (value === null || value === undefined) continue;
            const type = typeof value;
            if (type !== 'string' && type !== 'number' && type !== 'boolean') continue;
            const rendered = String(value);
            if (!rendered) continue;
            pairs.push(`${key}=${clip(rendered, 40)}`);
            if (pairs.length >= 4) break;
        }
        return pairs.join(' ');
    }

    function call(name, input) {
        // MCP 工具名形如 mcp__server__tool，按服务器 + 工具展示
        if (typeof name === 'string' && name.startsWith('mcp__')) {
            const parts = name.split('__');
            const server = parts[1] || '';
            const tool = parts.slice(2).join('__') || name;
            return { icon: '⚙', label: 'MCP', detail: clip(`${server} · ${tool}`) };
        }
        const fn = CALLS[name];
        if (fn) {
            try {
                const display = fn(input && typeof input === 'object' ? input : {});
                if (display && (display.label || display.detail)) {
                    return {
                        icon: display.icon || '⚙',
                        label: display.label || name,
                        detail: clip(display.detail || ''),
                    };
                }
            } catch (e) {
                // 展示函数异常不能影响渲染，继续走兜底
            }
        }
        return { icon: '⚙', label: name || '工具', detail: primitiveArgs(input) };
    }

    // 工具的动作标签（不依赖 input）：工具调用标题的「前面部分」
    function callLabel(name) {
        if (typeof name === 'string' && name.startsWith('mcp__')) {
            return 'MCP';
        }
        const fn = CALLS[name];
        if (fn) {
            try {
                const display = fn({});
                if (display && display.label) return String(display.label);
            } catch (e) {
                // 忽略，回退到工具名
            }
        }
        return name || '工具';
    }

    function fmtDuration(ms) {
        if (!isNum(ms) || ms < 1) return '';
        if (ms < 1000) return `${Math.round(ms)}ms`;
        const seconds = ms / 1000;
        if (seconds < 60) return `${seconds.toFixed(1)}s`;
        const minutes = Math.floor(seconds / 60);
        const rest = Math.round(seconds % 60);
        if (minutes < 60) return `${minutes}m ${rest}s`;
        return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
    }

    function result(name, content, meta, isError) {
        const m = meta && typeof meta === 'object' ? meta : {};
        const duration = fmtDuration(m.duration_ms);

        if (isError) {
            const action = callLabel(name).replace(/^运行\s+/, '');
            const label = action ? `${action} 失败` : '失败';
            const firstLine = typeof content === 'string' ? clip(content.split('\n')[0], 80) : '';
            return { icon: '✗', label, detail: join(firstLine, duration) };
        }

        let detail = '';
        switch (name) {
            case 'read':
                if (isNum(m.pages)) detail = `${m.pages} 页`;
                else if (isNum(m.lines_shown)) {
                    detail = `${m.lines_shown} 行`;
                    if (isNum(m.total_lines) && m.total_lines > m.lines_shown) {
                        detail += ` / 共 ${m.total_lines} 行`;
                    }
                }
                break;
            case 'write':
                if (isNum(m.lines)) detail = `${m.lines} 行`;
                break;
            case 'edit':
                if (isNum(m.replacements)) detail = `替换 ${m.replacements} 处`;
                break;
            case 'grep':
                if (isNum(m.num_matches)) {
                    detail = `${m.num_matches} 处匹配`;
                    if (isNum(m.num_files)) detail += ` · ${m.num_files} 个文件`;
                } else if (isNum(m.num_files)) {
                    detail = `${m.num_files} 个文件`;
                }
                break;
            case 'glob':
                if (isNum(m.num_files)) {
                    detail = isNum(m.total_files) && m.total_files > m.num_files
                        ? `${m.num_files} / ${m.total_files} 个文件`
                        : `${m.num_files} 个文件`;
                }
                break;
            case 'bash':
            case 'pwsh':
                if (isNum(m.exit_code) && m.exit_code !== 0) {
                    detail = `退出码 ${m.exit_code}`;
                }
                break;
            case 'web_search':
            case 'deepseek_web_search':
                if (isNum(m.num_results)) detail = `${m.num_results} 条结果`;
                break;
            case 'textbook_search':
                if (isNum(m.num_hits)) detail = `${m.num_hits} 条命中`;
                break;
            case 'send_user_file':
                if (isNum(m.num_files)) detail = `${m.num_files} 个文件`;
                break;
            case 'session_search':
                if (isNum(m.num_sessions)) detail = `${m.num_sessions} 个会话`;
                break;
        }

        if (name === 'todo_write') {
            const counts = m.counts || {};
            const done = isNum(counts.completed) ? counts.completed : 0;
            const total = isNum(counts.total) ? counts.total : 0;
            const progress = total ? `${done}/${total} 已完成` : '';
            return { icon: '✓', label: '任务清单设置成功', detail: join(progress, duration) };
        }

        const action = callLabel(name).replace(/^运行\s+/, '');
        const label = action ? `${action} 完成` : '完成';
        return { icon: '✓', label, detail: join(detail, duration) };
    }

    // 审批等待中的工具结果：审批卡才是交互面，结果气泡不渲染，
    // 更不能显示成「失败」。meta 是权威信号，文本前缀兼容旧会话与实时事件。
    function isPendingApproval(content, meta) {
        if (meta && meta.awaiting_approval === true) return true;
        if (typeof content !== 'string') return false;
        if (content.startsWith('该操作需要用户确认，正在询问用户')) return true;
        return content.startsWith('Error: 该') && content.includes('等待权限判定');
    }

    // 纯文本标题：分享页等直接拼 HTML 的渲染点使用
    function titleText(display) {
        if (!display) return '';
        return [display.icon, display.label, display.detail ? `· ${display.detail}` : '']
            .filter(Boolean)
            .join(' ');
    }

    function titleEl(display) {
        const el = document.createElement('div');
        el.className = 'tool-title';
        const icon = document.createElement('span');
        icon.className = 'tool-icon';
        icon.textContent = display.icon || '';
        const label = document.createElement('span');
        label.className = 'tool-label';
        label.textContent = display.label || '';
        el.appendChild(icon);
        el.appendChild(label);
        if (display.detail) {
            const detail = document.createElement('span');
            detail.className = 'tool-detail';
            detail.textContent = display.detail;
            detail.title = display.detail;
            el.appendChild(detail);
        }
        return el;
    }

    // 调用卡：标题行 + 可折叠的原始参数（默认收起）
    function renderCall(contentDiv, name, input) {
        contentDiv.appendChild(titleEl(call(name, input)));
        if (!input) return;
        if (typeof input === 'object' && Object.keys(input).length === 0) return;
        const details = document.createElement('details');
        details.className = 'tool-args';
        const summary = document.createElement('summary');
        summary.textContent = '参数';
        const pre = document.createElement('pre');
        let raw = typeof input === 'string' ? input : JSON.stringify(input, null, 2);
        if (raw.length > MAX_ARGS_CHARS) {
            raw = raw.slice(0, MAX_ARGS_CHARS) + '\n... (内容过长已截断)';
        }
        pre.textContent = raw;
        details.appendChild(summary);
        details.appendChild(pre);
        contentDiv.appendChild(details);
    }

    function renderTodoCard(todos, counts) {
        const total = counts && isNum(counts.total) ? counts.total : todos.length;
        const completed = counts && isNum(counts.completed)
            ? counts.completed
            : todos.filter(t => t && t.status === 'completed').length;
        const card = document.createElement('div');
        card.className = 'todo-result-card';

        const bar = document.createElement('div');
        bar.className = 'todo-result-bar';
        const fill = document.createElement('div');
        fill.className = 'todo-result-fill';
        fill.style.width = `${total ? Math.round((completed / total) * 100) : 0}%`;
        bar.appendChild(fill);
        card.appendChild(bar);

        const list = document.createElement('div');
        list.className = 'todo-result-list';
        todos.forEach(todo => {
            if (!todo || typeof todo.content !== 'string') return;
            const status = ['pending', 'in_progress', 'completed'].includes(todo.status)
                ? todo.status : 'pending';
            const row = document.createElement('div');
            row.className = `todo-result-item ${status.replace('_', '-')}`;
            const icon = document.createElement('span');
            icon.className = 'todo-result-icon';
            icon.textContent = status === 'completed' ? '✓' :
                status === 'in_progress' ? '◉' : '○';
            const label = document.createElement('span');
            label.className = 'todo-result-text';
            label.textContent = todo.content;
            row.appendChild(icon);
            row.appendChild(label);
            list.appendChild(row);
        });
        card.appendChild(list);
        return card;
    }

    // 结果卡：摘要标题行 + 原有正文
    function renderResult(contentDiv, name, content, meta, isError) {
        contentDiv.appendChild(titleEl(result(name, content, meta, isError)));
        // todo_write 成功：标题显示「任务清单设置成功 + 进度」，正文改成
        // 当前任务清单卡片，不再展示工具的英文回执。
        if (name === 'todo_write' && !isError) {
            const todos = meta && Array.isArray(meta.todos) ? meta.todos : [];
            if (todos.length) {
                contentDiv.appendChild(renderTodoCard(todos, meta.counts || {}));
            }
            return;
        }
        const pre = document.createElement('pre');
        pre.textContent = typeof content === 'string' ? content : JSON.stringify(content, null, 2);
        contentDiv.appendChild(pre);
    }

    window.ToolDisplay = {
        call, result, titleText, renderCall, renderResult, fmtDuration, isPendingApproval,
    };
})();
