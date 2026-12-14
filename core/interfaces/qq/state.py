"""QQ 接入端的持久化状态。

存放位置 ``data/cili/tools/qq/state.json``——系统级而非 per-workspace，
因为「当前工作区」本身就是状态的一部分。旧扁平字段名是 ``owner_openid``。
共享实现见 ``core/interfaces/common/state.py`` 的 ``ChannelStateStore``。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from core import paths
from core.interfaces.common.session_routing import bind_workspace
from core.interfaces.common.state import AccountState as _AccountState
from core.interfaces.common.state import ChannelStateStore
from core.interfaces.common.state import ChatState as _ChatState

bind_workspace = bind_workspace


def state_path() -> Path:
    """状态文件路径（惰性求值，便于测试 monkeypatch ``data_dir``）。"""
    return paths.data_dir() / "tools" / "qq" / "state.json"


@dataclass
class QQChatState(_ChatState):
    """一个聊天的当前工作区/会话绑定。"""


@dataclass
class QQAccountState(_AccountState):
    """一个账号的状态切片。"""

    CHAT_TYPE = QQChatState


_store = ChannelStateStore(
    state_path=state_path,
    account_cls=QQAccountState,
    legacy_owner_key="owner_openid",
    log_tag="qq",
    channel="qq",
    session_title="QQ 会话",
)


def load_account_state(account_id: str) -> QQAccountState:
    return _store.load(account_id)


def save_account_state(account_id: str, account: QQAccountState) -> bool:
    return _store.save(account_id, account)


def ensure_session(
    account: QQAccountState, chat_id: str, cfg, *, account_id: str = "",
) -> QQChatState:
    from core.interfaces.common.session_routing import ensure_session as _ensure

    return _ensure(
        account, chat_id, cfg,
        session_title=_store.session_title, log_tag=_store.log_tag,
        channel=_store.channel, account_id=account_id,
    )
