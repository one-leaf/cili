"""会话路由：按通道三元组选择/创建会话（latest / dedicated 模式）。

持久化状态（ChatState/AccountState）在 ``core/interfaces/common/state.py``；
本模块只做「这回合落到哪个会话」的决策与标记维护。
"""

from __future__ import annotations

import logging
from pathlib import Path

from core.channels import get_channel, marker_metadata, session_marker
from core.interfaces.common.state import AccountState, ChatState
from core.session.session_format import INDEX_FILE
from core.session.session_modes import (
    DEFAULT_SESSION_MODE,
    SESSION_MODE_DEDICATED,
    SESSION_MODES,
    normalize_session_mode,
)

logger = logging.getLogger(__name__)


# ─── 会话读取/创建 ──────────────────────────────────────────────────


def _sessions_dir(workspace_uuid: str) -> Path:
    from core.workspace.workspaces import get_workspace_sessions_dir

    return get_workspace_sessions_dir(workspace_uuid)


def _list_sessions(workspace_uuid: str) -> list[dict]:
    """工作区会话摘要（已按 updated_at 倒序；metadata 已摊平）。"""
    from core.session.session import SessionStore

    if not workspace_uuid:
        return []
    return SessionStore.list_sessions(_sessions_dir(workspace_uuid))


def _session_exists(workspace_uuid: str, session_id: str) -> bool:
    """绑定的会话是否仍存在（可能已被 Web 删除）。"""
    if not workspace_uuid or not session_id:
        return False
    return (_sessions_dir(workspace_uuid) / session_id / INDEX_FILE).exists()


def newest_visible_session(workspace_uuid: str) -> str:
    """工作区最近更新的**未隐藏、非定时任务**会话 id（latest 模式口径）。

    cron 自动化会话不属于「人和 AI 的对话」：任务跑得再新，也不该成为
    下一条消息的落点（用户仍可在 /s 列表里手动指过去）。
    """
    for s in _list_sessions(workspace_uuid):
        if s.get("hidden"):
            continue
        if session_marker(s)[0] == "cron":
            continue
        if str(s.get("name") or "").startswith("[Cron]"):   # 旧数据无标记
            continue
        return str(s.get("session_id") or "")
    return ""


def newest_marked_session(
    workspace_uuid: str, channel: str, account_id: str = "", chat_id: str = "",
) -> str:
    """最近更新的、归属标记与三元组完全一致的会话 id（dedicated 模式口径）。"""
    want = (channel, account_id or "", chat_id or "")
    for s in _list_sessions(workspace_uuid):
        if session_marker(s) == want:
            return str(s.get("session_id") or "")
    return ""


def create_marked_session(
    workspace_uuid: str, title: str, channel: str,
    account_id: str = "", chat_id: str = "", log_tag: str = "",
) -> str:
    """新建会话并盖通道归属标记（§3.6：没有合适会话就新建）。"""
    from core.session.session import SessionStore

    sessions_dir = _sessions_dir(workspace_uuid)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    store = SessionStore.create_new_session(
        sessions_dir, title,
        metadata=marker_metadata(channel, account_id, chat_id),
    )
    logger.info(
        f"[{log_tag or channel}/state] 新建独立会话："
        f"{workspace_uuid} → {store.session_id}（{title}）"
    )
    return store.session_id


def _session_meta(workspace_uuid: str, session_id: str) -> dict:
    from core.session.session import read_meta

    return read_meta(_sessions_dir(workspace_uuid) / session_id)


def _stamp_marker(
    workspace_uuid: str, session_id: str, channel: str,
    account_id: str, chat_id: str,
) -> None:
    """给已存在会话补写标记。

    有活跃 runner 时改它的内存对象并 save（否则 runner 下次 checkpoint
    会用旧 metadata 覆盖磁盘标记）；没有则直接原子改写 meta.json。
    """
    marker = marker_metadata(channel, account_id, chat_id)
    try:
        from core.session.session_registry import registry, session_key

        runner = registry.get(session_key(workspace_uuid, session_id))
        session = getattr(runner, "session", None) if runner is not None else None
        if session is not None and hasattr(session, "metadata"):
            session.metadata.update(marker)
            session.save(force=True)
            return
    except Exception:  # noqa: BLE001 — 标记失败不该阻断回合
        logger.warning("[channel/state] 经 runner 补写会话标记失败，改走 meta.json", exc_info=True)

    from core.session.session import mark_session_meta

    mark_session_meta(_sessions_dir(workspace_uuid) / session_id, marker)


def _legacy_adoptable(chat: ChatState, channel: str, title: str) -> bool:
    """旧绑定是否可被收养为该通道的独立会话。

    条件：会话存在、没有任何通道标记、标题等于该通道的旧默认标题
    （「QQ 会话」/「微信会话」）。旧回退可能把绑定指到 Web 会话上，
    标题不符即排除，避免把别家的会话改写成自己的。
    """
    if not chat.session_id or not _session_exists(chat.workspace_uuid, chat.session_id):
        return False
    meta = _session_meta(chat.workspace_uuid, chat.session_id)
    if not meta:
        return False
    if session_marker(meta.get("metadata")) != ("", "", ""):
        return False
    return str(meta.get("name") or "") == title


def _effective_mode(chat: ChatState, cfg) -> str:
    """锁定 > 聊天级覆盖 > 账号级默认（非法值回落 dedicated）。"""
    if bool(getattr(cfg, "session_locked", False)):
        return SESSION_MODE_DEDICATED
    if chat.session_mode in SESSION_MODES:
        return chat.session_mode
    return normalize_session_mode(getattr(cfg, "session_mode", ""), DEFAULT_SESSION_MODE)


def effective_session_mode(chat: ChatState, cfg) -> str:
    """公开的只读版本（指令层展示用）。"""
    return _effective_mode(chat, cfg)


def bind_workspace(account: AccountState, chat_id: str, cfg) -> ChatState:
    """解析某个聊天的当前**工作区**（会话由 :func:`resolve_turn_session` 决定）。

    锁定 → 强制默认工作空间；否则「聊天已绑定 → 账号默认 → Default」。
    绑定失效（会话被删）时清空会话与 pin——**不再回退到「工作区最新会话」**，
    那条旧路径正是 QQ/微信串进 Web 会话的来源。
    """
    from core.workspace.workspace_migration import ensure_default_workspace
    from core.workspace.workspaces import find_workspace_entry

    def _valid_ws(uuid: str) -> bool:
        return bool(uuid) and find_workspace_entry(uuid) is not None

    chat = account.chat(chat_id)

    if cfg.workspace_locked:
        target = cfg.default_workspace_uuid if _valid_ws(cfg.default_workspace_uuid) \
            else (ensure_default_workspace() or "")
    elif _valid_ws(chat.workspace_uuid):
        target = chat.workspace_uuid
    elif _valid_ws(cfg.default_workspace_uuid):
        target = cfg.default_workspace_uuid
    else:
        target = ensure_default_workspace() or ""

    if chat.workspace_uuid != target:
        chat.workspace_uuid = target
        chat.session_id = ""      # 换了工作区，原会话不再适用
        chat.pinned = False
    if not _session_exists(chat.workspace_uuid, chat.session_id):
        chat.session_id = ""
        chat.pinned = False
    return chat


def resolve_turn_session(
    account: AccountState,
    chat_id: str,
    cfg,
    *,
    channel: str,
    account_id: str = "",
    title: str = "",
    create: bool = True,
) -> ChatState:
    """解析本回合的目标会话（模式的唯一入口）。

    顺序：pin → 旧绑定收养（仅独立模式）→ 模式匹配 → 新建并盖标记。
    """
    chat = bind_workspace(account, chat_id, cfg)
    if not chat.workspace_uuid:
        return chat

    chan = get_channel(channel)
    title = title or (chan.default_session_title if chan else channel)

    if chat.pinned and _session_exists(chat.workspace_uuid, chat.session_id):
        return chat

    mode = _effective_mode(chat, cfg)
    if mode == SESSION_MODE_DEDICATED and _legacy_adoptable(chat, channel, title):
        _stamp_marker(chat.workspace_uuid, chat.session_id, channel, account_id, chat_id)
        chat.pinned = True
        logger.info(
            f"[{channel}/state] 收养旧绑定会话：{chat.workspace_uuid} → {chat.session_id}"
        )
        return chat

    if mode == SESSION_MODE_DEDICATED:
        sid = newest_marked_session(chat.workspace_uuid, channel, account_id, chat_id)
    else:
        sid = newest_visible_session(chat.workspace_uuid)

    if not sid and create:
        sid = create_marked_session(
            chat.workspace_uuid, title, channel, account_id, chat_id, log_tag=channel,
        )
    chat.session_id = sid
    return chat


def peek_turn_session(
    chat: ChatState,
    cfg,
    *,
    channel: str,
    account_id: str = "",
    chat_id: str = "",
    title: str = "",
) -> str:
    """按模式的只读预览（不建会话、不写标记）——供 /status、/mode、/w 展示。"""
    if not chat.workspace_uuid:
        return ""
    if chat.pinned and _session_exists(chat.workspace_uuid, chat.session_id):
        return chat.session_id

    chan = get_channel(channel)
    title = title or (chan.default_session_title if chan else channel)
    mode = _effective_mode(chat, cfg)
    if mode == SESSION_MODE_DEDICATED:
        sid = newest_marked_session(chat.workspace_uuid, channel, account_id, chat_id)
        if not sid and _legacy_adoptable(chat, channel, title):
            return chat.session_id
        return sid
    return newest_visible_session(chat.workspace_uuid)


def ensure_session(
    account: AccountState,
    chat_id: str,
    cfg,
    *,
    session_title: str,
    log_tag: str,
    channel: str,
    account_id: str = "",
) -> ChatState:
    """薄封装：显式 channel 的 ``resolve_turn_session``（不再按标题猜通道）。"""
    return resolve_turn_session(
        account, chat_id, cfg,
        channel=channel, account_id=account_id, title=session_title,
        create=True,
    )
