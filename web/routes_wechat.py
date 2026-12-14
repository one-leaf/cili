"""微信接入端路由：扫码登录、状态、登出（按账号寻址）。

**为什么单独一个路由域**（而不是塞进 ``routes_config``）：扫码登录是一套有状态的
流程（取码 → 轮询 → 拿凭证），与「读写 setting.json」是两回事；凭证也不进
setting.json（见 ``core/interfaces/wechat/account.py``），所以这里与 ``/api/config``
没有共享的写入路径。

**多账号**（设计 §7.2）：全部端点按账号寻址（``/api/wechat/accounts/{id}/...``），
状态接口返回账号列表。旧的无账号路径不保留别名（§7.3）——前端与后端同时改，
保留别名只会让「单账号思维」在代码里长期残留。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from core.interfaces.wechat.account import clear_account, load_account
from core.interfaces.wechat.config import load_wechat_accounts
from core.interfaces.wechat.login import WechatLoginStore
from core.interfaces.wechat.protocol import WechatApiError
from web.deps import (
    interface_restart,
    interface_running,
    interface_stop,
    teen_guard,
    validate_account_id,
)

router = APIRouter()
logger = logging.getLogger(__name__)

# 扫码会话表：进程级单例（每个会话自带 600s TTL，按 session_id 分键）。
# 多账号同时扫码天然支持；测试 monkeypatch 本模块的 _store。
_store: WechatLoginStore | None = None


def get_login_store() -> WechatLoginStore:
    """取（惰性建）扫码会话表。"""
    global _store
    if _store is None:
        _store = WechatLoginStore()
    return _store


# ─── 接入端生命周期的小助手 ───────────────────────────────────────────
#
# 接入端本身由 app_context 启动（无参 = 全部账号）。这里全部防御式导入：
# 登录/状态查询不该因为「接入端没启用、没加载」而报 500。


def _interface_running(account_id: str) -> bool:
    return interface_running("core.interfaces.wechat", "wechat_interface_running", account_id)


async def _stop_interface(account_id: str) -> bool:
    """停掉指定账号的宿主。返回是否真的停了一个在跑的实例。"""
    return await interface_stop(
        "core.interfaces.wechat", "stop_wechat_interface", "wechat_interface_running", account_id
    )


async def _restart_interface(account_id: str) -> None:
    """登录态变了 → 重启该账号的轮询（旧 client 还攥着旧 token）。"""
    await interface_restart(
        "core.interfaces.wechat", "stop_wechat_interface", "start_wechat_interface", account_id
    )


# ─── 扫码登录（按账号） ───────────────────────────────────────────────


@router.post("/api/wechat/accounts/{account_id}/login/start",
             dependencies=[Depends(teen_guard("config_update"))])
async def wechat_login_start(account_id: str, force: bool = False) -> dict[str, Any]:
    """开始指定账号的扫码登录。``force=true`` 时忽略本地已有凭证，强制重新扫码。"""
    account_id = validate_account_id(account_id)
    try:
        return await get_login_store().start(account_id, force=force)
    except WechatApiError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


@router.get("/api/wechat/accounts/{account_id}/login/status")
async def wechat_login_status(
    account_id: str,
    session_id: str = Query(""),
    verify_code: str = Query(""),
) -> dict[str, Any]:
    """轮询扫码状态（前端每 2s 调一次）。拿到凭证后只重启该账号的轮询。"""
    account_id = validate_account_id(account_id)
    if not session_id:
        raise HTTPException(status_code=400, detail="缺少 session_id")
    result = await get_login_store().poll(session_id, verify_code=verify_code)
    if result.get("status") == "succeeded":
        await _restart_interface(account_id)
    return result


@router.post("/api/wechat/accounts/{account_id}/login/cancel")
async def wechat_login_cancel(account_id: str, session_id: str = Query("")) -> dict[str, Any]:
    """取消扫码登录（关掉该会话的 HTTP 客户端）。"""
    account_id = validate_account_id(account_id)
    if not session_id:
        raise HTTPException(status_code=400, detail="缺少 session_id")
    return await get_login_store().cancel(session_id)


# ─── 状态与登出 ───────────────────────────────────────────────────────


@router.get("/api/wechat/status")
async def wechat_status() -> dict[str, Any]:
    """接入端状态（账号列表）。**不含任何凭证**（token 只存在于账号文件）。"""
    accounts: list[dict[str, Any]] = []
    for cfg in load_wechat_accounts():
        account = load_account(cfg.id)
        accounts.append({
            "id": cfg.id,
            "label": cfg.label,
            "enabled": cfg.enabled,
            "running": _interface_running(cfg.id),
            "logged_in": account.has_token(),
            "ilink_user_id": account.ilink_user_id,
            "ilink_bot_id": account.ilink_bot_id,
            "base_url": account.base_url or cfg.base_url,
        })
    return {"accounts": accounts}


@router.post("/api/wechat/accounts/{account_id}/logout",
             dependencies=[Depends(teen_guard("config_update"))])
async def wechat_logout(account_id: str) -> dict[str, Any]:
    """登出指定账号：先停该账号的宿主再清凭证。

    顺序不能反——轮询还攥着 token 的时候把文件删了，它会一直拿着失效凭证转。
    """
    account_id = validate_account_id(account_id)
    stopped = await _stop_interface(account_id)
    cleared = clear_account(account_id)
    return {
        "success": cleared,
        "stopped": stopped,
        "message": "已登出，请重新扫码登录。" if cleared else "清除本地凭证失败。",
    }
