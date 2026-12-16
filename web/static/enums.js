// ── 前后端共享枚举常量（静态镜像） ──
// 修改后端词表时同步本文件，避免各页面手抄副本：
// - EXEC_TERMINAL：core/turn/exec_state.py::TERMINAL
// - APPROVAL_DECISION_LABELS：core/approval/approval_labels.py / permission_rules 的 allow/ask/deny
// - SESSION_CHANNEL_LABELS：core/channels.py::CHANNELS 的 id → 中文标签
const EXEC_TERMINAL = Object.freeze(['completed', 'failed', 'error', 'timeout', 'stopped', 'wrapup']);
const APPROVAL_DECISION_LABELS = Object.freeze({ allow: '允许', deny: '禁止', ask: '询问' });
const SESSION_CHANNEL_LABELS = Object.freeze({
    web: '网页', qq: 'QQ', wechat: '微信', email: '邮件', cron: '定时',
});
