// ── tool-display.js ── 工具调用/结果的展示层
// 把工具名与参数翻译成「动作 + 对象」的一行摘要，供历史渲染、实时流、
// 分享页共用。只做确定性格式化，不调用模型；未知工具回退到参数预览。

(function () {
    'use strict';

    const MAX_DETAIL = 120;
    const MAX_ARGS_CHARS = 20000;
    // 结果卡正文的裁切高度写在 style.css 的 .tool-output.collapsed 上（5.5 行）；
    // 是否裁切由 JS 按文本估算行数判断（不能用 scrollHeight，见 wrapCollapsible）。

    // 工具标题图标：统一 14px 描边 SVG（viewBox 24），fillTitle 负责渲染，
    // titleText 的纯文本场景（分享页/子代理卡/流式标题）退回字符字形
    const ICON_ATTRS = 'width="14" height="14" viewBox="0 0 24 24" fill="none" '
        + 'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"';
    const ICON_PATHS = {
        window: '<rect x="3" y="4" width="18" height="16" rx="2"/><line x1="3" y1="9" x2="21" y2="9"/>',
        globe: '<circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/>',
        search: '<circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>',
        'book-open': '<path d="M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z"/><path d="M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z"/>',
        terminal: '<polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/>',
        'file-text': '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/>',
        'file-plus': '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="12" y1="18" x2="12" y2="12"/><line x1="9" y1="15" x2="15" y2="15"/>',
        pencil: '<path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/>',
        code: '<polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/>',
        server: '<rect x="2" y="2" width="20" height="8" rx="2"/><rect x="2" y="14" width="20" height="8" rx="2"/><line x1="6" y1="6" x2="6.01" y2="6"/><line x1="6" y1="18" x2="6.01" y2="18"/>',
        'check-circle': '<path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/>',
        star: '<polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/>',
        archive: '<polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/>',
        bot: '<rect x="4" y="8" width="16" height="12" rx="2"/><line x1="8" y1="8" x2="8" y2="4"/><line x1="16" y1="8" x2="16" y2="4"/><circle cx="9" cy="14" r="1"/><circle cx="15" cy="14" r="1"/>',
        workflow: '<line x1="6" y1="3" x2="6" y2="15"/><circle cx="18" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M18 9a9 9 0 0 1-9 9"/>',
        'list-checks': '<path d="M3 17l2 2 4-4"/><path d="M3 7l2 2 4-4"/><line x1="13" y1="6" x2="21" y2="6"/><line x1="13" y1="12" x2="21" y2="12"/><line x1="13" y1="18" x2="21" y2="18"/>',
        'help-circle': '<circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/><line x1="12" y1="17" x2="12.01" y2="17"/>',
        mail: '<path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z"/><polyline points="22 6 12 13 2 6"/>',
        'alarm-clock': '<circle cx="12" cy="13" r="8"/><polyline points="12 9 12 13 14 14"/><line x1="5" y1="3" x2="2" y2="6"/><line x1="22" y1="6" x2="19" y2="3"/><line x1="6.38" y1="18.7" x2="4" y2="21"/><line x1="17.62" y1="18.7" x2="20" y2="21"/>',
        clock: '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
        'message-square': '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
        sigma: '<path d="M18 4H6l6 8-6 8h12"/>',
        repeat: '<polyline points="17 1 21 5 17 9"/><path d="M3 11V9a4 4 0 0 1 4-4h14"/><polyline points="7 23 3 19 7 15"/><path d="M21 13v2a4 4 0 0 1-4 4H3"/>',
        send: '<line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/>',
        bell: '<path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/>',
        folder: '<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>',
        plug: '<path d="M12 22v-5"/><path d="M9 8V2"/><path d="M15 8V2"/><path d="M18 8v5a4 4 0 0 1-4 4h-4a4 4 0 0 1-4-4V8z"/>',
        wrench: '<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/>',
        gear: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
        check: '<polyline points="20 6 9 17 4 12"/>',
        x: '<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>',
    };
    const ICON_GLYPHS = {
        window: '◫', globe: '◎', search: '⌕', 'book-open': '▤', terminal: '$',
        'file-text': '→', 'file-plus': '←', pencil: '✎', code: '>', server: '⇄',
        'check-circle': '✔', star: '✦', archive: '✦', bot: '◈', workflow: '◈',
        'list-checks': '#', 'help-circle': '?', mail: '✉', 'alarm-clock': '◷',
        clock: '◷', 'message-square': '⇄', sigma: '⌗', repeat: '⇩', send: '⇧',
        bell: '🔔', folder: '⌗', plug: '⚙', wrench: '⚙', gear: '⚙', check: '✓', x: '✗',
    };

    function iconSvg(key) {
        const body = ICON_PATHS[key] || ICON_PATHS.wrench;
        return `<svg ${ICON_ATTRS}>${body}</svg>`;
    }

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

    // 浏览器动作摘要：旧 browser(action=...) 与 browser_* 工具共用
    function browserDisplay(action, i = {}) {
        const ref = text(i.ref || i.target || i.source);
        let target = '';
        // 每个动作展示最有辨识度的目标：URL / 元素 ref / 选择器 / 输入内容等
        switch (action) {
            case 'navigate': target = clip(text(i.url)); break;
            case 'find': target = clip(text(i.pattern || i.text || i.regex)); break;
            case 'click':
                target = join(
                    ref,
                    i.doubleClick === true ? '双击' : '',
                    i.button === 'right' ? '右键' : '',
                );
                break;
            case 'fill':
            case 'type': target = join(ref, clip(text(i.text))); break;
            case 'press': target = join(ref, text(i.key)); break;
            case 'hover': target = ref; break;
            case 'drag':
                target = join(
                    text(i.ref || i.source || i.startTarget),
                    text(i.target_ref || i.target || i.endTarget),
                );
                break;
            case 'upload':
                target = join(
                    ref,
                    Array.isArray(i.paths)
                        ? `${i.paths.length} 个文件`
                        : clip(text(i.path)),
                );
                break;
            case 'drop':
                target = join(
                    ref,
                    Array.isArray(i.paths) ? `${i.paths.length} 个文件` : '',
                    i.data && typeof i.data === 'object'
                        ? `${Object.keys(i.data).length} 项数据` : '',
                );
                break;
            case 'select_option':
                target = join(
                    ref,
                    text(i.value) || text(i.label),
                    Array.isArray(i.values) ? `${i.values.length} 项` : '',
                );
                break;
            case 'fill_form': target = Array.isArray(i.fields) ? `${i.fields.length} 项` : ''; break;
            case 'scroll':
                target = join(
                    text(i.direction),
                    isNum(i.amount) ? `${i.amount}px` : '',
                    ref,
                );
                break;
            case 'wait_for':
                target = join(
                    text(i.selector),
                    clip(text(i.text || i.textGone)),
                    isNum(i.time) ? `${i.time}s` : '',
                );
                break;
            case 'get_text':
            case 'extract': target = text(i.selector); break;
            case 'extract_table': target = isNum(i.index) ? `表格 #${i.index}` : ''; break;
            case 'execute': target = join(clip(text(i.script || i.function)), text(i.target)); break;
            case 'screenshot':
                target = join(text(i.screenshot_path || i.filename), ref,
                    i.fullPage === true ? '整页' : '');
                break;
            case 'save_pdf': target = text(i.pdf_path || i.filename); break;
            case 'switch_tab':
            case 'close_tab': target = isNum(i.tab_index) ? `标签 #${i.tab_index}` : ''; break;
            case 'download': target = join(clip(text(i.url)), ref, text(i.save_path)); break;
            case 'console': target = text(i.console_type || i.level); break;
            case 'requests': target = i.body ? '含响应体' : (i.details ? '含详情' : ''); break;
            case 'set_cookie':
                target = i.cookie && typeof i.cookie === 'object' ? text(i.cookie.name) : '';
                break;
            case 'get_cookies': target = clip(text(i.url)); break;
            default: target = clip(text(i.url));
        }
        return { icon: 'window', label: '浏览器', detail: join(action, target) };
    }

    // 工具回执里的后台任务号：创建是 `Task ID: bg-3`，读写是 `Task bg-3 ...` /
    // `[Task bg-3 still running]`。任务号是进程级全局计数，不按会话归零，
    // 所以必须和它对应的命令展示在同一张卡上才认得出。
    function backgroundTaskId(content) {
        if (typeof content !== 'string') return '';
        const match = content.match(/Task ID: (bg-\d+)/)
            || content.match(/Task (bg-\d+)/);
        return match ? match[1] : '';
    }

    // bash / pwsh 共用：run 显示命令，其余动作是后台任务管理（没有 command 参数）
    function shellDisplay(label, i = {}) {
        const action = text(i.action) || 'run';
        if (action === 'list') return { icon: 'terminal', label, detail: '列出后台任务' };
        if (action === 'read') {
            return { icon: 'terminal', label, detail: join('读取后台任务', text(i.task_id)) };
        }
        if (action === 'kill') {
            return { icon: 'terminal', label, detail: join('终止后台任务', text(i.task_id)) };
        }
        if (action === 'write_stdin') {
            return { icon: 'terminal', label, detail: join('写入后台任务', text(i.task_id)) };
        }
        // 后台启动：title 里点明「后台任务」，否则调用卡与普通命令无法区分，
        // 事后看到「读取后台任务 bg-3」也回不到是哪条命令
        const badge = i.run_in_background === true ? '后台任务' : '';
        // description 是模型给的简短动作说明，优先当标题；没给时退回命令文本
        return {
            icon: 'terminal',
            label,
            detail: join(badge, clip(text(i.description) || text(i.command))),
        };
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
            return { icon: 'file-text', label: '读取', detail: join(text(i.file_path), extra.join('，')) };
        },
        write(i = {}) {
            return { icon: 'file-plus', label: '写入', detail: text(i.file_path) };
        },
        edit(i = {}) {
            return { icon: 'pencil', label: '编辑', detail: text(i.file_path) };
        },
        bash(i = {}) {
            return shellDisplay('Bash', i);
        },
        pwsh(i = {}) {
            return shellDisplay('PowerShell', i);
        },
        python(i = {}) {
            const action = text(i.action) || 'execute';
            if (action === 'execute' || action === 'execute_file') {
                return { icon: 'code', label: 'Python', detail: clip(text(i.code) || text(i.script_file) || text(i.file_path)) };
            }
            return { icon: 'code', label: 'Python', detail: join(action, text(i.task_id)) };
        },
        grep(i = {}) {
            const pattern = text(i.pattern);
            return {
                icon: 'search',
                label: '搜索',
                detail: join(pattern ? `"${pattern}"` : '', text(i.path) || text(i.glob)),
            };
        },
        glob(i = {}) {
            return { icon: 'search', label: '查找文件', detail: join(text(i.pattern), text(i.path)) };
        },
        web_search(i = {}) {
            return { icon: 'globe', label: '联网搜索', detail: clip(text(i.query)) };
        },
        browser_web_search(i = {}) {
            return { icon: 'globe', label: '联网搜索', detail: clip(text(i.query)) };
        },
        deepseek_web_search(i = {}) {
            return { icon: 'globe', label: '联网搜索', detail: clip(text(i.query)) };
        },
        web_fetch(i = {}) {
            return { icon: 'globe', label: '读取网页', detail: clip(text(i.url)) };
        },
        deepseek_read_url(i = {}) {
            return { icon: 'globe', label: '读取网页', detail: clip(text(i.url)) };
        },
        browser(i = {}) {
            return browserDisplay(text(i.action), i);
        },
        browser_navigate(i = {}) { return browserDisplay('navigate', i); },
        browser_navigate_back(i = {}) { return browserDisplay('go_back', i); },
        browser_snapshot(i = {}) { return browserDisplay('snapshot', i); },
        browser_find(i = {}) { return browserDisplay('find', i); },
        browser_click(i = {}) { return browserDisplay('click', i); },
        browser_type(i = {}) { return browserDisplay(i.slowly ? 'type' : 'fill', i); },
        browser_press_key(i = {}) { return browserDisplay('press', i); },
        browser_select_option(i = {}) { return browserDisplay('select_option', i); },
        browser_tabs(i = {}) {
            const action = text(i.action);
            if (action === 'list') return { icon: 'window', label: '浏览器标签', detail: '列出' };
            if (action === 'new') {
                return {
                    icon: 'window', label: '浏览器标签',
                    detail: join(clip(text(i.url)), text(i.isolatedContext)),
                };
            }
            const idx = i.index ?? i.tab_id;
            if (action === 'select' || action === 'switch') {
                return browserDisplay('switch_tab', { tab_index: idx });
            }
            return browserDisplay('close_tab', { tab_index: idx });
        },
        browser_console_messages(i = {}) {
            return browserDisplay('console', { console_type: i.level, filename: i.filename });
        },
        browser_handle_dialog(i = {}) {
            const detail = i.list || i.clear
                ? '列出记录'
                : join(i.accept ? '接受' : '关闭', clip(text(i.promptText)));
            return { icon: 'window', label: '浏览器弹窗', detail };
        },
        browser_file_upload(i = {}) {
            return browserDisplay('upload', { ref: i.target, paths: i.paths });
        },
        browser_resize(i = {}) {
            return {
                icon: 'window', label: '浏览器窗口',
                detail: isNum(i.width) && isNum(i.height) ? `${i.width}×${i.height}` : '',
            };
        },
        browser_emulate_media(i = {}) {
            return {
                icon: 'window', label: '媒体模拟',
                detail: join(
                    text(i.colorScheme), text(i.reducedMotion),
                    text(i.forcedColors), text(i.contrast), text(i.media),
                ),
            };
        },
        browser_drop(i = {}) {
            return browserDisplay('drop', i);
        },
        browser_close() {
            return { icon: 'window', label: '浏览器', detail: '关闭浏览器' };
        },
        browser_run_code_unsafe(i = {}) {
            return {
                icon: 'window', label: '浏览器代码',
                detail: clip(text(i.code) || text(i.filename)),
            };
        },
        browser_debug(i = {}) {
            const action = text(i.action);
            const sub = text(i.sub_action);
            const detail = join(
                action, sub,
                clip(text(i.url || i.target || i.pattern || i.name || i.filename
                    || i.save_path || i.key || i.state || i.path)),
            );
            return { icon: 'window', label: '浏览器调试', detail };
        },
        browser_scroll(i = {}) { return browserDisplay('scroll', i); },
        browser_take_screenshot(i = {}) {
            return browserDisplay('screenshot', i);
        },
        browser_evaluate(i = {}) { return browserDisplay('execute', i); },
        browser_observe(i = {}) {
            const kind = text(i.kind) || 'console';
            if (kind === 'network') return browserDisplay('requests', i);
            if (kind === 'request') {
                return { icon: 'window', label: '浏览器', detail: `请求 #${i.index ?? -1}` };
            }
            if (kind === 'pageerror') {
                return { icon: 'window', label: '浏览器', detail: '页面异常' };
            }
            if (kind === 'websocket') {
                return { icon: 'window', label: '浏览器', detail: `WebSocket ${text(i.direction)}` };
            }
            return browserDisplay('console', i);
        },
        browser_extract(i = {}) {
            const kind = text(i.kind);
            if (kind === 'links') return browserDisplay('get_links', i);
            if (kind === 'table') return browserDisplay('extract_table', i);
            return browserDisplay(kind === 'selector' ? 'extract' : 'get_text', i);
        },
        browser_file(i = {}) {
            return browserDisplay(text(i.action) === 'download' ? 'download' : 'upload', i);
        },
        browser_storage(i = {}) {
            const action = text(i.action);
            const kind = text(i.kind) || 'cookie';
            if (kind !== 'cookie') {
                return { icon: 'window', label: '浏览器', detail: join(kind, action, text(i.key)) };
            }
            const mapped = action === 'set' ? 'set_cookie'
                : action === 'clear' ? 'clear_cookies' : 'get_cookies';
            return browserDisplay(mapped, i);
        },
        browser_api(i = {}) {
            return {
                icon: 'server', label: '后台接口',
                detail: join(text(i.method) || 'GET', clip(text(i.url))),
            };
        },
        browser_route(i = {}) {
            return {
                icon: 'window', label: '浏览器路由',
                detail: join(text(i.action), clip(text(i.pattern))),
            };
        },
        browser_verify(i = {}) {
            return {
                icon: 'check-circle', label: '浏览器断言',
                detail: Array.isArray(i.checks) ? `${i.checks.length} 项` : '',
            };
        },
        browser_evidence(i = {}) {
            return { icon: 'window', label: '浏览器证据', detail: text(i.action) };
        },
        browser_context(i = {}) {
            return { icon: 'window', label: '浏览器上下文', detail: join(text(i.action), text(i.name)) };
        },
        browser_emulate(i = {}) {
            return {
                icon: 'window', label: '浏览器仿真',
                detail: join(
                    isNum(i.width) && isNum(i.height) ? `${i.width}×${i.height}` : '',
                    text(i.color_scheme),
                    i.offline === true ? '离线' : '',
                ),
            };
        },
        browser_pdf(i = {}) { return browserDisplay('save_pdf', { pdf_path: i.filename }); },
        browser_dialog(i = {}) { return browserDisplay('dialogs', i); },
        browser_wait_for(i = {}) { return browserDisplay('wait_for', i); },
        browser_hover(i = {}) { return browserDisplay('hover', { ref: i.target }); },
        browser_drag(i = {}) {
            return browserDisplay('drag', {
                ref: i.startTarget ?? i.source,
                target_ref: i.endTarget ?? i.target,
            });
        },
        browser_history(i = {}) {
            const action = text(i.action);
            const mapped = action === 'back' ? 'go_back'
                : action === 'forward' ? 'go_forward' : 'reload';
            return browserDisplay(mapped, i);
        },
        browser_fill_form(i = {}) { return browserDisplay('fill_form', i); },
        browser_reset(i = {}) { return browserDisplay('reset', i); },
        skill(i = {}) {
            const action = text(i.action);
            // search 定位到 query，read 定位到 skill_id（含可选子文件）；list 只显示动作
            const target = action === 'search'
                ? text(i.query)
                : join(text(i.skill_id), text(i.file));
            return { icon: 'star', label: '技能', detail: join(action, target) };
        },
        agent(i = {}) {
            const action = text(i.action) || 'spawn';
            if (action === 'spawn') return { icon: 'bot', label: '子代理', detail: clip(text(i.task)) };
            return { icon: 'bot', label: '子代理', detail: join(action, text(i.agent_id)) };
        },
        workflow(i = {}) {
            return { icon: 'workflow', label: '工作流', detail: join(text(i.action), text(i.name) || text(i.workflow_id)) };
        },
        todo_write(i = {}) {
            const n = Array.isArray(i.todos) ? i.todos.length : 0;
            return { icon: 'list-checks', label: '更新任务清单', detail: n ? `${n} 项` : '' };
        },
        ask_user(i = {}) {
            const n = Array.isArray(i.questions) ? i.questions.length : 0;
            return { icon: 'help-circle', label: '询问用户', detail: n ? `${n} 个问题` : '' };
        },
        memory(i = {}) {
            const action = text(i.action);
            // find 的定位参数是 query，其余动作是 name；标题格式与 read 一致
            const target = action === 'find' ? text(i.query) : text(i.name);
            return { icon: 'archive', label: '记忆', detail: join(action, target) };
        },
        mail(i = {}) {
            return { icon: 'mail', label: '邮件', detail: join(text(i.action), text(i.to), text(i.uid)) };
        },
        cron(i = {}) {
            return { icon: 'alarm-clock', label: '定时任务', detail: join(text(i.action), text(i.name)) };
        },
        message_bus(i = {}) {
            return { icon: 'message-square', label: '会话消息', detail: join(text(i.action), text(i.to_session) || text(i.to_agent)) };
        },
        clock(i = {}) {
            // clock 有 now（读时间）和 sleep（等待）两种动作，标签不能写成「等待」
            const action = text(i.action) || 'now';
            const target = action === 'sleep'
                ? `${isNum(i.seconds) ? i.seconds : 1} 秒`
                : text(i.timezone);
            return { icon: 'clock', label: '时间', detail: join(action, target) };
        },
        latex(i = {}) {
            return { icon: 'sigma', label: 'LaTeX', detail: join(text(i.action), text(i.tex_file)) };
        },
        pdf2markdown(i = {}) {
            return { icon: 'repeat', label: '转换 PDF', detail: text(i.file_path) };
        },
        office2pdf(i = {}) {
            return { icon: 'repeat', label: '转换 Office', detail: join(text(i.action), text(i.file_path)) };
        },
        send_user_file(i = {}) {
            const n = Array.isArray(i.paths) ? i.paths.length : 0;
            return { icon: 'send', label: '交付文件', detail: join(n ? `${n} 个` : '', clip(text(i.note), 40)) };
        },
        send_notification(i = {}) {
            return { icon: 'bell', label: '通知', detail: clip(text(i.title)) };
        },
        read_tool_result(i = {}) {
            return { icon: 'file-text', label: '读取工具输出', detail: text(i.tool_use_id) };
        },
        session_search(i = {}) {
            return { icon: 'search', label: '搜索历史会话', detail: clip(text(i.query)) };
        },
        tool_search(i = {}) {
            return { icon: 'search', label: '搜索工具', detail: clip(text(i.query)) };
        },
        runtime_status() {
            return { icon: 'gear', label: '运行状态', detail: '' };
        },
        temp(i = {}) {
            return { icon: 'folder', label: '临时文件', detail: join(text(i.action), text(i.name)) };
        },
        mcp(i = {}) {
            return { icon: 'plug', label: 'MCP', detail: join(text(i.server), text(i.action)) };
        },
        textbook_find(i = {}) {
            return {
                icon: 'book-open',
                label: '查找教材',
                detail: clip(join(text(i.stage), text(i.subject), text(i.grade), text(i.edition), text(i.volume), text(i.keyword))),
            };
        },
        textbook_search(i = {}) {
            return { icon: 'book-open', label: '搜索教材', detail: clip(text(i.query)) };
        },
        textbook_read(i = {}) {
            return { icon: 'book-open', label: '读取教材', detail: join(text(i.book), text(i.chapter)) };
        },
        textbook_outline(i = {}) {
            return { icon: 'book-open', label: '教材目录', detail: join(text(i.book), text(i.chapter)) };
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
            return { icon: 'plug', label: 'MCP', detail: clip(`${server} · ${tool}`) };
        }
        const fn = CALLS[name];
        if (fn) {
            try {
                const display = fn(input && typeof input === 'object' ? input : {});
                if (display && (display.label || display.detail)) {
                    return {
                        icon: display.icon || 'wrench',
                        label: display.label || name,
                        detail: clip(display.detail || ''),
                    };
                }
            } catch (e) {
                // 展示函数异常不能影响渲染，继续走兜底
            }
        }
        return { icon: 'wrench', label: name || '工具', detail: primitiveArgs(input) };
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
            return { icon: 'x', label, detail: join(firstLine, duration) };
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
                // 创建/读取/终止后台任务时，把任务号放到结果卡标题上：
                // 调用卡只有命令文本，任务号原本埋在正文里，事后无法对应
                {
                    const taskId = backgroundTaskId(content);
                    if (taskId) detail = join(`后台任务 ${taskId}`, detail);
                }
                break;
            case 'python':
                // Python 的后台任务也走 action=read/kill/write_stdin + task_id
                {
                    const taskId = backgroundTaskId(content);
                    if (taskId) detail = `后台任务 ${taskId}`;
                }
                break;
            case 'web_search':
            case 'browser_web_search':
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
            return { icon: 'check', label: '任务清单设置成功', detail: join(progress, duration) };
        }

        const action = callLabel(name).replace(/^运行\s+/, '');
        const label = action ? `${action} 完成` : '完成';
        return { icon: 'check', label, detail: join(detail, duration) };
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
        return [ICON_GLYPHS[display.icon] || '', display.label, display.detail ? `· ${display.detail}` : '']
            .filter(Boolean)
            .join(' ');
    }

    // 标题内容：图标 + 动作 + 对象摘要（结果卡标题与调用卡 summary 共用）
    function fillTitle(el, display, withIcon) {
        if (withIcon) {
            const icon = document.createElement('span');
            icon.className = 'tool-icon';
            icon.innerHTML = iconSvg(display.icon);
            el.appendChild(icon);
        }
        const label = document.createElement('span');
        label.className = 'tool-label';
        label.textContent = display.label || '';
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

    function titleEl(display) {
        const el = document.createElement('div');
        el.className = 'tool-title';
        return fillTitle(el, display, true);
    }

    // bash/pwsh 展开后直接显示命令原文（保留换行）；其余参数仍走 JSON
    function callArgsText(name, input) {
        if ((name === 'bash' || name === 'pwsh') && input && typeof input === 'object') {
            const action = text(input.action) || 'run';
            if (action === 'run' && typeof input.command === 'string' && input.command) {
                return input.command;
            }
        }
        return typeof input === 'string' ? input : JSON.stringify(input, null, 2);
    }

    // 调用卡：标题即 details 的 summary（行首箭头折叠），收起时只有标题一行
    function renderCall(contentDiv, name, input) {
        const display = call(name, input);
        const hasArgs = !!input
            && !(typeof input === 'object' && Object.keys(input).length === 0);
        if (!hasArgs) {
            contentDiv.appendChild(titleEl(display));
            return;
        }
        const details = document.createElement('details');
        details.className = 'tool-args';
        const summary = document.createElement('summary');
        summary.className = 'tool-title';
        fillTitle(summary, display, true);
        const pre = document.createElement('pre');
        let raw = callArgsText(name, input);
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

    // 工作区相对路径 → 文件接口 URL；工作区外的绝对路径返回空（接口不提供）
    function workspaceFileUrl(path) {
        const ws = typeof currentWorkspace !== 'undefined' ? currentWorkspace : null;
        const uuid = ws && ws.uuid;
        if (!path || !uuid) return '';
        let rel = String(path).replace(/\\/g, '/');
        const dir = ws.directory ? String(ws.directory).replace(/\\/g, '/').replace(/\/+$/, '') : '';
        if (dir && rel.toLowerCase().indexOf(dir.toLowerCase() + '/') === 0) {
            rel = rel.slice(dir.length + 1);
        } else if (/^[a-zA-Z]:\//.test(rel) || rel.charAt(0) === '/') {
            return '';
        }
        const encoded = rel.split('/').map(encodeURIComponent).join('/');
        return `/api/workspaces/${encodeURIComponent(uuid)}/files/${encoded}`;
    }

    // 工具结果里的图片 URL：优先 _meta.image_refs（历史消息每张图都有 sidecar
    // 副本，工作区外也能显示）；实时事件没有 refs，退回解析正文里的
    // [Image: path (image/png)]（read 读图 / PDF 渲染页）。
    const IMAGE_RESULT_RE = /\[Image: (.+?)(?: \(page \d+\))? \((image\/[\w+.-]+)\)\]/gi;
    const IMAGE_EXT_RE = /\.(png|jpe?g|gif|webp|bmp)$/i;

    function resultImageUrls(name, content, meta) {
        const urls = [];
        const refs = meta && Array.isArray(meta.image_refs) ? meta.image_refs : [];
        refs.forEach(ref => {
            const url = workspaceFileUrl(ref && ref.path);
            if (url) urls.push(url);
        });
        if (!urls.length && (name === 'read' || name === 'read_image') && typeof content === 'string') {
            let match;
            IMAGE_RESULT_RE.lastIndex = 0;
            while ((match = IMAGE_RESULT_RE.exec(content))) {
                // PDF 渲染页的 path 指向 .pdf，img 标签渲染不了，只取真图片文件
                if (!IMAGE_EXT_RE.test(match[1])) continue;
                const url = workspaceFileUrl(match[1]);
                if (url) urls.push(url);
            }
        }
        return urls;
    }

    function renderImageThumbs(contentDiv, urls) {
        const wrap = document.createElement('div');
        wrap.className = 'tool-images';
        urls.forEach(url => {
            const link = document.createElement('a');
            link.href = url;
            link.target = '_blank';
            link.rel = 'noopener';
            const img = document.createElement('img');
            img.src = url;
            img.alt = '图片';
            img.loading = 'lazy';
            img.addEventListener('error', () => link.remove());
            link.appendChild(img);
            wrap.appendChild(link);
        });
        contentDiv.appendChild(wrap);
    }

    // 结果卡：摘要标题行 + 原有正文
    function renderResult(contentDiv, name, content, meta, isError) {
        const display = result(name, content, meta, isError);
        contentDiv.appendChild(titleEl(display));
        // todo_write 成功：标题显示「任务清单设置成功 + 进度」，正文改成
        // 当前任务清单卡片，不再展示工具的英文回执。
        if (name === 'todo_write' && !isError) {
            const todos = meta && Array.isArray(meta.todos) ? meta.todos : [];
            if (todos.length) {
                contentDiv.appendChild(renderTodoCard(todos, meta.counts || {}));
            }
            return;
        }
        const urls = isError ? [] : resultImageUrls(name, content, meta);
        if (urls.length) {
            renderImageThumbs(contentDiv, urls);
            return;
        }
        const pre = document.createElement('pre');
        pre.textContent = typeof content === 'string' ? content : JSON.stringify(content, null, 2);
        const title = [display.label, display.detail].filter(Boolean).join(' · ');
        contentDiv.appendChild(wrapCollapsible(pre, title));
    }

    // 输出预览：超过 5.5 行时裁切显示、不出现滚动条，点击整块打开弹框看全文。
    // 全文来自 pre.textContent（裁切只是 CSS，文本始终完整在 DOM 里）。
    //
    // 行数判定不能依赖布局量：消息气泡带 content-visibility: auto，离屏时内部
    // pre 的 scrollHeight/clientHeight 会被压成同一个估算值（实测内容 30 行
    // 也报 sh===ch）。这里按纯文本估算行数，与是否已渲染无关。
    function wrapCollapsible(pre, title) {
        const wrap = document.createElement('div');
        wrap.className = 'tool-output';
        wrap.appendChild(pre);

        const text = pre.textContent || '';
        // 调用时元素尚未挂载，量不到真实宽度：按工具卡常见可用宽度估算。
        // 工具卡撑满消息区，正文可用宽度约等于消息区宽减两侧 padding 与滚动条。
        const chatBox = document.getElementById('chat-messages');
        const boxWidth = chatBox ? chatBox.clientWidth : 0;
        const avail = Math.max(200, (boxWidth || 800) - 90);
        // 等宽字体 12px：半角约 7.2px，全角（CJK）约 12px。按字符权重累加，
        // 否则中文输出会被低估行数而不裁切。
        const perLine = Math.max(16, Math.floor(avail / 7.2));
        let lines = 0;
        for (const raw of text.split('\n')) {
            let width = 0;
            for (const ch of raw) {
                width += /[⺀-鿿가-힯豈-﫿︰-﹏＀-｠￠-￦　-〿぀-ヿ]/.test(ch)
                    ? 1.67   // 全角 ≈ 12px / 7.2px
                    : 1;
            }
            lines += Math.max(1, Math.ceil(width / perLine));
        }

        if (lines <= 5.5) return wrap;

        wrap.classList.add('collapsed');
        wrap.title = '点击查看完整输出';
        wrap.addEventListener('click', () => {
            openToolOutputModal(text, title);
        });
        return wrap;
    }

    // 全文弹框：内容直接取自已渲染的 pre，不重新请求。
    function openToolOutputModal(text, title) {
        const modal = document.getElementById('tool-output-modal');
        const body = document.getElementById('tool-output-modal-body');
        const heading = document.getElementById('tool-output-modal-title');
        if (!modal || !body) return;
        if (heading) heading.textContent = title || '工具输出';
        body.textContent = text;
        modal.style.display = 'flex';
        body.scrollTop = 0;
    }

    window.ToolDisplay = {
        call, result, titleText, renderCall, renderResult, fmtDuration, isPendingApproval,
        workspaceFileUrl,
    };
})();
