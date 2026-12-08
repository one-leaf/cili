// ── 长文本转附件策略（单一来源）──
// 依据：后端 core/turn_queue.py 的 MAX_TEXT = 8000 字符（队列容量保护，非输入上限）。
// 粘贴/拖放/发送兜底三处共用本文件，避免各自写阈值而漂移。
//
// 两条路径的阈值刻意不同：
//   粘贴/拖放 —— 4000 字符或 60 行。转附件有代价（模型多跑一轮 read），
//                所以要求「确实是大段」，不拿折叠类项目的 3 行阈值。
//   发送兜底 —— 7000 字符，且不看行数。手打的文本是用户有意写的，
//                没到快撞墙就不该动它。
// 本文件必须在 app.js 之前加载（它只在事件回调里被调用，但常量是顶层 const）。

const PASTE_CHAR_THRESHOLD = 4000;   // 与 core/editor_context.MAX_SELECTION_CHARS 同数
const PASTE_LINE_THRESHOLD = 60;     // 输入框最大 500px ≈ 25 行可见，两屏以上才转
const SEND_CHAR_THRESHOLD = 7000;    // 贴近 MAX_TEXT=8000，留 1000 余量

/** 粘贴/拖放：按字符数或行数判定是否算「大段」。 */
function isLongPaste(text) {
    if (typeof text !== 'string') return false;
    const trimmed = text.trim();
    if (!trimmed) return false;
    if (trimmed.length >= PASTE_CHAR_THRESHOLD) return true;
    return trimmed.split('\n').length >= PASTE_LINE_THRESHOLD;
}

/** 发送兜底：只看字符数——手打的文本不能因「行数多」就被搬进文件。 */
function isOversizeForSend(text) {
    return typeof text === 'string' && text.trim().length >= SEND_CHAR_THRESHOLD;
}

/** UTF-8 字节数 → 「4.9 KB」。用 Blob 取字节长度，大文本零拷贝。 */
function formatTextSize(text) {
    const bytes = new Blob([text]).size;
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

/** chip 标签：「粘贴的内容 · 4.9 KB · 128 行」，单行时省略行数。 */
function formatPasteLabel(text) {
    const lines = text.trim().split('\n').length;
    const parts = ['粘贴的内容', formatTextSize(text)];
    if (lines > 1) parts.push(`${lines} 行`);
    return parts.join(' · ');
}
