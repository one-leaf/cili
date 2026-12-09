// ── 用户发言定位气泡 ────────────────────────────────────────────────
// 在消息区右侧悬浮气泡，显示「视口顶部所在那一轮」的用户输入，点击回到该条。
// 视口里只要看得见用户自己的发言，气泡就隐藏——用户已能直接看到，无需提示，
// 也避免和右对齐的用户气泡重叠。该条滚出视口后气泡重新出现。
//
// 判定必须基于浏览器真实渲染结果，不能用 getBoundingClientRect：
// 消息气泡带 content-visibility: auto，离屏时按 contain-intrinsic-size(120px)
// 估算高度参与布局，真实高度可能几百像素——滚动过程中 rect 会整体偏移，
// 导致「已滚过去的一轮」被误判成当前轮。这里改用：
//   · elementFromPoint：视口顶部实际渲染的是哪条消息
//   · IntersectionObserver：哪些用户气泡真的在视口内

const USER_ANCHOR_MAX_CHARS = 60;
const USER_ANCHOR_PROBE_X = 40;   // 探测点 x（靠左，避开右侧悬浮气泡与滚动条）
// 视口判定容差：用户气泡贴在上沿附近时 IntersectionObserver 与 rect 判定会
// 相差几个像素（实测差 0px 时两边结论相反），留 24px 余量避免气泡闪烁
const USER_ANCHOR_VISIBLE_MARGIN = 24;

function _initChatUserAnchor() {
    const box = document.getElementById('chat-messages');
    const anchor = document.getElementById('chat-user-anchor');
    if (!box || !anchor) return;
    const textEl = anchor.querySelector('.chat-user-anchor-text');

    let bubbles = [];      // 缓存 .message.user 节点（文档顺序 = 时间顺序）
    let cacheDirty = true;
    let current = null;    // 当前展示的气泡：只在切换时写 DOM
    let frame = 0;
    let retry1 = 0;
    let retry2 = 0;
    let locked = null;     // 点击跳转后锁定的目标，直到用户主动上滚
    const visibleUsers = new Set();  // 由 IntersectionObserver 维护

    // IntersectionObserver 结果只在视口内相关元素被渲染后才有意义，
    // 因此每个用户气泡都要 observe；节点增减时同步注册表。
    const io = typeof IntersectionObserver === 'function'
        ? new IntersectionObserver((entries) => {
            for (const e of entries) {
                if (e.isIntersecting) visibleUsers.add(e.target);
                else visibleUsers.delete(e.target);
            }
            refresh();
        }, {
            root: box,
            threshold: 0,
            // 上下各放宽一点：贴上沿的气泡也算「看得见」，避免与 rect 判定来回抖
            rootMargin: `${USER_ANCHOR_VISIBLE_MARGIN}px 0px ${USER_ANCHOR_VISIBLE_MARGIN}px 0px`,
        })
        : null;

    function truncate(text) {
        const flat = String(text || '').replace(/\s+/g, ' ').trim();
        if (!flat) return '';
        return flat.length > USER_ANCHOR_MAX_CHARS
            ? flat.slice(0, USER_ANCHOR_MAX_CHARS) + '…'
            : flat;
    }

    function userTextOf(div) {
        // markdown 源在 data-raw-content；兜底取渲染后的纯文本
        return div.dataset.rawContent
            || div.querySelector('.message-content')?.textContent
            || '';
    }

    // 重建缓存：同时把观察目标同步给 IntersectionObserver
    function nodes() {
        if (cacheDirty) {
            const next = Array.from(box.querySelectorAll('.message.user'));
            if (io) {
                const nextSet = new Set(next);
                for (const old of bubbles) {
                    if (!nextSet.has(old)) {
                        visibleUsers.delete(old);
                        io.unobserve(old);
                    }
                }
                const prevSet = new Set(bubbles);
                for (const el of next) if (!prevSet.has(el)) io.observe(el);
            }
            bubbles = next;
            cacheDirty = false;
        }
        return bubbles;
    }

    // 视口顶部实际渲染的元素 → 它之前最近的一条用户气泡
    // 用 elementFromPoint 而不是 rect：视口内的元素一定已真实渲染
    function pickTarget() {
        const list = nodes();
        if (!list.length) return null;
        const rect = box.getBoundingClientRect();
        const maxProbe = Math.min(rect.height - 1, 400);
        let hit = null;
        for (let dy = 2; dy <= maxProbe; dy += 8) {
            const el = document.elementFromPoint(rect.left + USER_ANCHOR_PROBE_X, rect.top + dy);
            if (el && el !== box && box.contains(el)) {
                hit = el;
                break;
            }
        }
        if (!hit) {
            // 视口顶部全是 padding / 空白：取第一条仍在视口内的
            return list.find((div) => visibleUsers.has(div)) || list[0];
        }
        // 向上贴到最近的消息块；命中容器本身时直接用命中元素做文档顺序比较
        let node = hit;
        while (node && node !== box && !(node.classList && node.classList.contains('message'))) {
            node = node.parentElement;
        }
        const ref = node && node !== box ? node : hit;
        let pick = null;
        for (const u of list) {
            if (u === ref) { pick = u; break; }
            // ref.compareDocumentPosition(u) 含 PRECEDING 表示 u 在 ref 之前
            if (ref.compareDocumentPosition(u) & Node.DOCUMENT_POSITION_PRECEDING) pick = u;
            else break;
        }
        return pick;
    }

    function hide() {
        if (current) { current = null; anchor.hidden = true; }
    }

    function show(target) {
        const text = truncate(userTextOf(target));
        if (!text) {
            hide();
            return;
        }
        current = target;
        textEl.textContent = text;
        anchor.hidden = false;
    }

    function apply() {
        frame = 0;
        // 欢迎页、或内容不足以滚动时不需要定位提示
        if (box.querySelector('.welcome-message') || box.scrollHeight <= box.clientHeight + 4) {
            hide();
            return;
        }
        // 用户自己的发言就在视野里：无需提示（也避免压住右对齐的气泡）
        if (visibleUsers.size > 0) {
            hide();
            return;
        }
        // 点击跳转后的锁定：气泡保持在被点击的那条，直到用户主动上滚
        // 或该条滚出视口（拖滚动条等非 wheel 方式）。
        if (locked && box.contains(locked)) {
            const rect = box.getBoundingClientRect();
            const at = locked.getBoundingClientRect();
            if (at.top >= rect.top - 40 && at.top < rect.bottom) {
                if (locked !== current) show(locked);
                return;
            }
        }
        locked = null;
        const target = pickTarget();
        if (!target) {
            hide();
            return;
        }
        if (target === current) return;
        show(target);
    }

    // 合并到下一帧：滚动、流式追加、重建都走这里。
    // IntersectionObserver 的回调可能晚于 scroll 一帧，补两次延迟重算兜底。
    function refresh() {
        if (frame) return;
        frame = requestAnimationFrame(apply);
        clearTimeout(retry1);
        clearTimeout(retry2);
        retry1 = setTimeout(apply, 80);
        retry2 = setTimeout(apply, 250);
    }

    // 点击：滚回该条用户发言（停在距上沿 12px）
    // content-visibility:auto 下离屏气泡先按估算高度排版，滚动后才撑开，
    // 一次赋值会停偏，所以限定帧数反复校正。
    anchor.addEventListener('click', () => {
        if (!current) return;
        const target = current;
        locked = target;
        let frames = 30;
        const step = () => {
            const delta = target.getBoundingClientRect().top
                - box.getBoundingClientRect().top - 12;
            if (Math.abs(delta) <= 1 || frames-- <= 0) return;
            box.scrollTop += delta;
            requestAnimationFrame(step);
        };
        step();
        refresh();
    });

    // 用户主动向上滚动时解除锁定
    box.addEventListener('wheel', (e) => { if (e.deltaY < 0) locked = null; }, { passive: true });
    box.addEventListener('touchmove', () => { locked = null; }, { passive: true });

    box.addEventListener('scroll', refresh, { passive: true });
    if (typeof ResizeObserver === 'function') {
        new ResizeObserver(refresh).observe(box);
    }
    // 会话重建会整块换内容、容器尺寸可能不变：子节点变更同时让节点缓存失效
    if (typeof MutationObserver === 'function') {
        new MutationObserver(() => {
            cacheDirty = true;
            refresh();
        }).observe(box, { childList: true, subtree: true });
    }
    nodes();  // 首次注册观察目标
    apply();
}

document.addEventListener('DOMContentLoaded', _initChatUserAnchor);
