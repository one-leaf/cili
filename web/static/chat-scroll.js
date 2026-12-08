// ── 聊天滚动贴底状态：翻看历史时不被流式更新拽回底部 ──
// 由 chat/sidebar/sse-client/agent-cards 共用；在 utils.js 之后加载。

// 贴底状态由用户滚动位置决定：离底部超过阈值即视为「正在翻看历史」，
// 之后的追加/流式更新一律不再把视图拽回底部（此前各调用点都是无条件
// 滚到底，工具气泡延迟创建、流式帧刷新都会打断用户阅读）。
// 用户自己滚回底部附近即自动恢复贴底；显式动作（打开会话、发送消息）传
// force=true 强制回底。
let _chatPinnedToBottom = true;
let _chatPinBound = false;
// 程序化滚动的目标位置：scroll 事件异步到达时，用它区分「自己滚的」
// 和「用户滚的」，避免一批气泡瞬间插入后把贴底状态误判成未贴底。
let _chatAutoScrollTarget = null;
let _chatAutoScrollAt = 0;
let _chatResizeObserver = null;

// 取消息区最后一个可视「块」：直接子元素，回合流容器下钻一层
function _lastChatBlock(el) {
    let node = el.lastElementChild;
    while (node) {
        if (node.classList && node.classList.contains('turn-stream')) {
            const inner = node.lastElementChild;
            if (inner) {
                node = inner;
                continue;
            }
        }
        return node;
    }
    return null;
}

// 跟随判定：最后一个块只要还有任意部分落在可视范围内（部分显示也算）
function _chatLastBlockVisible(el) {
    const last = _lastChatBlock(el);
    if (!last) return true;
    const box = el.getBoundingClientRect();
    const rect = last.getBoundingClientRect();
    return rect.bottom > box.top && rect.top < box.bottom;
}

function _consumeAutoScroll(el) {
    if (_chatAutoScrollTarget === null) return false;
    // 超过 300ms 还没到目标，视为用户接管（例如拖滚动条），不再拦截。
    if (Date.now() - _chatAutoScrollAt > 300) {
        _chatAutoScrollTarget = null;
        return false;
    }
    // scroll 事件在设置 scrollTop 之后异步到达；期间可能又插入了新气泡，
    // 所以不能只看「是否已经到目标」，只要目标还在就视为程序化滚动。
    if (el.scrollTop + 1 >= _chatAutoScrollTarget) {
        _chatAutoScrollTarget = null;
    }
    return true;
}

function _bindChatPinTracking() {
    if (_chatPinBound) return;
    const el = document.getElementById('chat-messages');
    if (!el) return;
    _chatPinBound = true;
    el.addEventListener('scroll', () => {
        if (_consumeAutoScroll(el)) return;
        _chatPinnedToBottom = _chatLastBlockVisible(el);
    }, { passive: true });
    // 用户主动滚动时取消程序化标记，让下面的 scroll 事件按真实位置判定
    const clearAuto = () => { _chatAutoScrollTarget = null; };
    el.addEventListener('wheel', clearAuto, { passive: true });
    el.addEventListener('touchmove', clearAuto, { passive: true });
    // 快速批量插入/图片撑高/字体回流都会改 scrollHeight；贴底时跟随，
    // 不依赖每个调用点都记得 scheduleScrollToBottom。
    if (typeof ResizeObserver === 'function') {
        _chatResizeObserver = new ResizeObserver(() => {
            if (_chatPinnedToBottom) scrollChatIfNearBottom();
        });
        _chatResizeObserver.observe(el);
    }
    // 图片来自工作区文件接口（懒加载），尺寸要等解码后才撑开；ResizeObserver
    // 盯的是容器本身，看不到内容变高。load 不冒泡，用捕获阶段接住。
    el.addEventListener('load', (e) => {
        if (e.target && e.target.tagName === 'IMG' && _chatPinnedToBottom) {
            scrollChatIfNearBottom();
        }
    }, true);
}

function isChatPinnedToBottom() {
    _bindChatPinTracking();
    return _chatPinnedToBottom;
}

function setChatPinnedToBottom(pinned) {
    _chatPinnedToBottom = !!pinned;
    if (!_chatPinnedToBottom) _chatAutoScrollTarget = null;
}

// ── 重建前的阅读锚点 ──
// renderMessages 会清空消息区重建；content-visibility: auto 让离屏气泡没有
// 真实高度，重建后直接写回 scrollTop 会落在错误的行上（实测偏 16 条）。
// 重建前记下「第一条可见气泡 + 它相对容器顶的偏移」，重建后逐帧按偏移校正。
function captureChatScrollAnchor() {
    const el = document.getElementById('chat-messages');
    if (!el) return null;
    const boxTop = el.getBoundingClientRect().top;
    for (const node of el.children) {
        if (!node.classList || !node.classList.contains('message')) continue;
        const rect = node.getBoundingClientRect();
        if (rect.bottom > boxTop + 1) {
            const msgId = node.dataset.msgId;
            if (!msgId) return null;  // 没有稳定标识就直接放弃，退回 scrollTop
            // 同一条消息会有多个气泡（思考 / 工具 / 正文共用 _meta.id），
            // 只按 id 找会跳到同组第一个气泡上，要连出现序号一起记
            let ordinal = 0;
            let prev = node.previousElementSibling;
            while (prev) {
                if (prev.classList && prev.classList.contains('message')
                        && prev.dataset.msgId === msgId) ordinal += 1;
                prev = prev.previousElementSibling;
            }
            return { msgId, ordinal, offset: rect.top - boxTop };
        }
    }
    return null;
}

function restoreChatScrollAnchor(anchor) {
    if (!anchor) return;
    const el = document.getElementById('chat-messages');
    if (!el) return;
    const matches = [...el.querySelectorAll('.message[data-msg-id]')]
        .filter((node) => node.dataset.msgId === anchor.msgId);
    const target = matches[anchor.ordinal];
    if (!target) return;
    let cancelled = false;
    // 恢复窗口内用户自己滚动就立即让位，不和人抢滚动条
    const cancel = () => { cancelled = true; };
    el.addEventListener('wheel', cancel, { passive: true, once: true });
    el.addEventListener('touchmove', cancel, { passive: true, once: true });
    let stable = 0;
    let frames = 0;
    const step = () => {
        if (cancelled) return;
        frames += 1;
        const boxTop = el.getBoundingClientRect().top;
        const delta = (target.getBoundingClientRect().top - boxTop) - anchor.offset;
        if (Math.abs(delta) <= 1) {
            stable += 1;
            if (stable >= 2) return;
        } else {
            stable = 0;
            _chatAutoScrollTarget = el.scrollTop + delta;
            _chatAutoScrollAt = Date.now();
            el.scrollTop += delta;
        }
        if (frames < CHAT_RESTORE_MAX_FRAMES) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
}
const CHAT_RESTORE_MAX_FRAMES = 12;

function scrollChatIfNearBottom(force = false) {
    const el = document.getElementById('chat-messages');
    if (!el) return;
    _bindChatPinTracking();
    if (force) _chatPinnedToBottom = true;
    if (!_chatPinnedToBottom) return;
    const target = el.scrollHeight;
    _chatAutoScrollTarget = target;
    _chatAutoScrollAt = Date.now();
    el.scrollTop = target;
    // 消息气泡带 content-visibility: auto，离屏时按 120px 估算，进入视口才
    // 撑到真实高度 —— 一次赋值会停在「估算出来的底部」，随后内容增高把视图
    // 甩到上方。连续几帧重新贴底即可收敛（实测 2–3 帧）；用户中途滚走时
    // scroll 事件会清掉贴底状态，这里自然停止。
    if (_chatSettleFrames === 0) _chatSettleLoop(el);
}

// 贴底修正的有界重试：帧数上限保证不会和用户的滚动抢控制权。
const CHAT_SETTLE_MAX_FRAMES = 6;
let _chatSettleFrames = 0;
function _chatSettleLoop(el) {
    _chatSettleFrames = CHAT_SETTLE_MAX_FRAMES;
    // 「已经贴底」不能作为停止条件：估算高度下第一次检查必然成立，而真正
    // 撑开后底部还在更下面。改为要求「贴底且高度不再变化」连续两帧。
    let stable = 0;
    let lastH = -1;
    const step = () => {
        if (_chatSettleFrames <= 0) return;
        _chatSettleFrames -= 1;
        if (!_chatPinnedToBottom) { _chatSettleFrames = 0; return; }
        const h = el.scrollHeight;
        _chatAutoScrollTarget = h;
        _chatAutoScrollAt = Date.now();
        el.scrollTop = h;
        stable = (h === lastH) ? stable + 1 : 0;
        lastH = h;
        if (stable >= 2) { _chatSettleFrames = 0; return; }
        requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
}
