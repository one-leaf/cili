"""会话管理路由域（列表 / 详情 / 导入导出 / 批量 / 执行日志）。"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from fastapi import (
    APIRouter,
    Body,
    Depends,
    HTTPException,
)
from pydantic import BaseModel

from core.channels import (
    API_CREATE_CHANNEL_IDS,
    MARKER_ACCOUNT,
    MARKER_CHANNEL,
    marker_metadata,
)
from core.fs_utils import (
    atomic_write_json,
    load_json_or_backup,
)
from core.media.image_pipeline import build_history_view
from core.media.text_extract import real_user_text
from core.paths import sessions_dir_for_data_dir
from core.session.session import (
    MESSAGES_FILE,
    META_FILE,
    TITLE_SOURCE_USER,
    SessionStore,
    is_real_user_input,
    load_history_messages,
    load_history_meta,
    preview_from_messages,
    read_jsonl,
    read_meta,
    session_display_name,
    session_key,
    title_source,
)
from core.session.session_control import activity_map as session_activity_map
from core.session.session_events import publish_session_changed
from core.session.session_format import INDEX_FILE
from core.session.session_owner import (
    is_mine,
    owner_fields,
    owner_label,
)
from core.teen.teen_mode import (
    deny_message,
    get_teen_mode,
)
from core.time_utils import now_str
from web.deps import (
    _SAFE_ID_RE,
    registry,
    require_session_dir,
    require_workspace_data_dir,
    teen_guard,
    validate_exec_id,
    validate_session_id,
)
from web.session_history import (
    _resolve_tool_results_for_session,
    _step_session_execution,
    _ui_history_from_runner,
    redact_workflow_secrets,
)

router = APIRouter()
logger = logging.getLogger(__name__)
class CreateSessionRequest(BaseModel):
    name: str = "New Session"
    # 会话归属通道：Web 界面默认 web；远程通道由各自接入端创建
    channel: str = "web"
class RenameSessionRequest(BaseModel):
    name: str
class SetHiddenRequest(BaseModel):
    hidden: bool
class BatchSessionRequest(BaseModel):
    session_ids: list[str]
    action: str  # "hide", "unhide", "delete"
def _scan_session_brief(session_dir: Path) -> tuple[str, int]:
    """回退扫描 jsonl：取最后一条含文本的 user 消息预览 + 消息数。

    仅用于升级前写入的 meta.json（缺 preview/message_count 字段）时一次性回退，
    不回写磁盘，由下一次 checkpoint save() 自然收敛。
    """
    preview = ""
    message_count = 0
    for line in read_jsonl(session_dir / MESSAGES_FILE):
        message_count += 1
        if line.get("role") != "user":
            continue
        msg = {"role": "user", "content": line.get("content", ""),
               "_meta": line.get("meta") or {}}
        # 跳过 baseline / 附件 / 合成消息，只取真实用户输入
        if not is_real_user_input(msg):
            continue
        text = real_user_text(msg, join_all=True).strip()
        if text:
            preview = text[:200]
    return preview, message_count
@router.get("/api/workspaces/{workspace_uuid}/sessions")
async def list_sessions(
    workspace_uuid: str,
    scope: str = "all",
    ws_dir: Path = Depends(require_workspace_data_dir),
):
    """List sessions in a workspace; scope=mine|all|others."""
    sessions_dir = sessions_dir_for_data_dir(ws_dir)
    if not sessions_dir.exists():
        return {"sessions": []}

    # 逐会话读 meta 属阻塞 IO（会话多时可达数百 ms），放线程里避免卡住事件循环
    session_list = await asyncio.to_thread(_collect_session_list, sessions_dir)
    if scope == "mine":
        session_list = [s for s in session_list if s.get("owner_mine") is True]
    elif scope == "others":
        session_list = [s for s in session_list if s.get("owner_mine") is not True]

    # 运行态随列表一并返回：首屏就能标出哪些会话还在跑，不必等轮询
    activity = session_activity_map(workspace_uuid)

    # 先排序再剥离内部字段：把 pop 写进 sort 的 key 里带副作用，难读
    session_list.sort(key=lambda s: s.get("_mtime", 0), reverse=True)
    for s in session_list:
        s.pop("_mtime", None)
        live = activity.get(s["session_id"]) or {}
        s["running"] = bool(live.get("running"))
        s["background"] = int(live.get("background") or 0)
    return {"sessions": session_list}
@router.get("/api/workspaces/{workspace_uuid}/sessions/activity")
async def list_session_activity(
    workspace_uuid: str,
    ws_dir: Path = Depends(require_workspace_data_dir),
):
    """工作区内活跃会话的运行态（侧栏轮询用）：``session_id -> 状态``。"""
    # ws_dir 只为复用工作区存在性/迁移/青少年模式守卫，此处不需要其值
    return {"activity": session_activity_map(workspace_uuid)}
def _collect_session_list(sessions_dir: Path) -> list[dict]:
    """遍历会话目录收集 meta 摘要（同步实现，供 list_sessions 丢进线程执行）。"""
    session_list = []
    for session_dir in sessions_dir.iterdir():
        if not session_dir.is_dir():
            continue
        index_file = session_dir / INDEX_FILE
        if not index_file.exists():
            continue
        meta_file = session_dir / META_FILE
        try:
            if meta_file.exists():
                # 新格式：纯 meta 读（preview/message_count 已由 checkpoint 下沉）
                meta = read_meta(session_dir)
                metadata = meta.get("metadata", {})
                mtime = meta_file.stat().st_mtime
                preview = meta.get("preview", "")
                message_count = meta.get("message_count", 0)
                if "preview" not in meta or "message_count" not in meta:
                    preview, message_count = _scan_session_brief(session_dir)
                session_list.append({
                    "session_id": meta.get("session_id") or session_dir.name,
                    "name": meta.get("name", "Unnamed"),
                    "created_at": metadata.get("created_at", ""),
                    "updated_at": metadata.get("updated_at", ""),
                    "message_count": message_count,
                    "agent_count": metadata.get("agent_count", metadata.get("subagent_count", 0)),
                    "preview": preview,
                    "display_name": session_display_name(meta.get("name", ""), preview),
                    "title_source": title_source(metadata),
                    "hidden": metadata.get("hidden", False),
                    "channel": metadata.get(MARKER_CHANNEL, ""),
                    "channel_account": metadata.get(MARKER_ACCOUNT, ""),
                    **owner_fields(metadata),
                    "_mtime": mtime,
                })
            else:
                # 旧单文件格式（无 meta.json）：直读 index.json 的 name/metadata，只读不迁移
                old = load_json_or_backup(index_file, {}) or {}
                old_messages = old.get("messages", [])
                if not isinstance(old_messages, list):
                    old_messages = []
                metadata = old.get("metadata", {})
                session_list.append({
                    "session_id": old.get("session_id") or session_dir.name,
                    "name": old.get("name", "Unnamed"),
                    "created_at": metadata.get("created_at", ""),
                    "updated_at": metadata.get("updated_at", ""),
                    "message_count": len(old_messages),
                    "agent_count": metadata.get("agent_count", metadata.get("subagent_count", 0)),
                    "preview": preview_from_messages(old_messages),
                    "display_name": session_display_name(
                        old.get("name", ""), preview_from_messages(old_messages)
                    ),
                    "title_source": title_source(metadata),
                    "hidden": metadata.get("hidden", False),
                    "channel": metadata.get(MARKER_CHANNEL, ""),
                    "channel_account": metadata.get(MARKER_ACCOUNT, ""),
                    **owner_fields(metadata),
                    "_mtime": index_file.stat().st_mtime,
                })
        except Exception as e:
            logger.error(f"Failed to read session {index_file}: {e}")

    return session_list
@router.get("/api/workspaces/{workspace_uuid}/sessions/{session_id}")
async def get_session(
    workspace_uuid: str,
    session_id: str,
    limit: int | None = None,
    offset: int = 0,
    ws_dir: Path = Depends(require_workspace_data_dir)
):
    """Get a specific session with messages.

    Args:
        limit: 返回消息数量限制，None 表示返回全部
        offset: 从末尾向前偏移的消息数（0 = 从末尾开始）

    默认行为：limit=None 返回所有消息（向后兼容）
    分页加载：limit=50, offset=0 返回最近 50 条消息
    """
    validate_session_id(session_id)
    session_dir = sessions_dir_for_data_dir(ws_dir) / session_id
    index_file = session_dir / INDEX_FILE
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Session not found")

    try:
        # UI 读完整历史（含压缩前所有消息）。会话有 runner 时直接取内存状态：
        # 回合进行中 commits 只在 checkpoint 同步，磁盘视图会缺块级 _meta
        # （工具名/耗时/外置输出路径），切会话或刷新就显示成「路径缺失」。
        meta = load_history_meta(session_dir)
        runner = registry.get(session_key(workspace_uuid, session_id))
        messages = None
        if runner is not None:
            try:
                messages = await asyncio.to_thread(_ui_history_from_runner, runner)
            except Exception:  # noqa: BLE001 —— 快照撞上并发改写时退回磁盘视图
                logger.exception("[session] 运行中会话消息快照失败，回退磁盘历史")
                messages = None
        if messages is None:
            messages = load_history_messages(session_dir)
            # 磁盘历史可能早于图片引用化策略：内联 base64 原样下发会让长会话
            # 变成几十 MB 的 JSON + 每回合重建时重解码。只改视图，不动文件。
            messages = build_history_view(messages)

        total_count = len(messages)

        # 分页处理
        if limit is not None:
            # offset=0 表示最后 limit 条，offset=limit 表示再往前 limit 条
            end_idx = total_count - offset
            start_idx = max(0, end_idx - limit)
            messages = messages[start_idx:end_idx]
            has_more = start_idx > 0
        else:
            has_more = False

        # 从外部文件按需注入工具结果内容（前端渲染需要）；
        # 同步读多文件，放线程池避免阻塞事件循环（审查 P2）
        await asyncio.to_thread(
            _resolve_tool_results_for_session, messages, session_dir, workspace_uuid)
        # 步骤会话提示词/turn_user_intent 含真实密码（执行器需要），只读展示面前脱敏
        metadata = meta.get("metadata", {}) or {}
        messages = await asyncio.to_thread(
            redact_workflow_secrets, messages, workspace_uuid, metadata)
        metadata_view = await asyncio.to_thread(
            redact_workflow_secrets, metadata, workspace_uuid, metadata)

        # 任务清单存放在独立的 todo 文件里（不随会话 metadata 落盘）：
        # 切换会话/刷新页面后前端要从这里恢复，不能只靠 metadata.todos（旧格式）
        from core.todo_store import read_todos
        todos = read_todos(session_id, workspace_uuid)

        return {
            "session_id": meta.get("session_id", session_id),
            "name": meta.get("name", "New Session"),
            "metadata": metadata_view,
            "todos": todos,
            "messages": messages,
            "total_count": total_count,
            "has_more": has_more,
            **owner_fields(metadata),
        }
    except Exception as e:
        logger.error(f"Failed to read session {session_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to read session")
@router.get("/api/workspaces/{workspace_uuid}/sessions/{session_id}/export")
async def export_session(workspace_uuid: str, session_id: str,
                         ws_dir: Path = Depends(require_workspace_data_dir)):
    """导出会话为可再次导入的 JSON（完整历史，工具结果内容内联）。"""
    validate_session_id(session_id)
    session_dir = sessions_dir_for_data_dir(ws_dir) / session_id
    require_session_dir(session_dir)
    try:
        meta = await asyncio.to_thread(load_history_meta, session_dir)
        messages = await asyncio.to_thread(load_history_messages, session_dir)
        # 导出要求完整内容，不套 UI 显示截断
        await asyncio.to_thread(
            _resolve_tool_results_for_session, messages, session_dir, workspace_uuid, True)
        messages = await asyncio.to_thread(
            redact_workflow_secrets, messages, workspace_uuid,
            meta.get("metadata") or {})
    except Exception as e:
        logger.error(f"Failed to export session {session_id}: {e}")
        raise HTTPException(status_code=500, detail="导出会话失败")
    # 工具结果已内联；去掉外部文件引用，避免导入后指向新会话目录里不存在的文件
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("_meta"), dict):
                block["_meta"].pop("output_path", None)
    return {
        "format": "cili-session",
        "version": 1,
        "name": meta.get("name", "会话"),
        "created_at": (meta.get("metadata") or {}).get("created_at", ""),
        "messages": messages,
    }
@router.post("/api/workspaces/{workspace_uuid}/sessions/import")
async def import_session(workspace_uuid: str, payload: dict = Body(...),
                         ws_dir: Path = Depends(require_workspace_data_dir)):
    """从导出文件导入会话：新建会话并写回历史消息。"""
    raw_messages = payload.get("messages") if isinstance(payload, dict) else None
    if not isinstance(raw_messages, list):
        raise HTTPException(status_code=400, detail="导入文件缺少 messages")
    if len(raw_messages) > 5000:
        raise HTTPException(status_code=400, detail="消息过多（最多 5000 条）")
    cleaned: list[tuple[str, object, dict | None]] = []
    for item in raw_messages:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="消息格式非法")
        role = str(item.get("role") or "")
        content = item.get("content")
        # system 是安全边界的系统事件（环境 baseline / 循环警告等），导出会保留，
        # 导入时必须原样接受，否则带事件的会话导出后无法再导入。
        if role not in ("user", "assistant", "system") or not isinstance(content, (str, list)):
            raise HTTPException(status_code=400, detail="消息格式非法（role/content）")
        if isinstance(content, list):
            # 外部工具结果文件不随导入复制；内容已内联在 block 里
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("_meta"), dict):
                    block["_meta"].pop("output_path", None)
        meta = item.get("_meta") if isinstance(item.get("_meta"), dict) else None
        if meta is not None:
            # jsonl 序号属于原会话文件，导入后要重新分配，否则新消息不会落盘
            meta = {k: v for k, v in meta.items() if k != "seq"}
        cleaned.append((role, content, meta))
    name = str(payload.get("name") or "").strip()[:100] or "导入的会话"
    sessions_dir = sessions_dir_for_data_dir(ws_dir)

    def _do_import() -> SessionStore:
        session = SessionStore.create_new_session(
            sessions_dir, name, metadata=marker_metadata("web"))
        for role, content, meta in cleaned:
            session.add_message(role, content, meta=meta)
        session.save(force=True)
        return session

    try:
        session = await asyncio.to_thread(_do_import)
    except Exception as e:
        logger.error(f"Failed to import session: {e}")
        raise HTTPException(status_code=500, detail="导入会话失败")
    publish_session_changed(workspace_uuid, session.session_id, "created")
    return session.to_dict()
@router.post("/api/workspaces/{workspace_uuid}/sessions")
async def create_session(workspace_uuid: str, request: CreateSessionRequest, ws_dir: Path = Depends(require_workspace_data_dir)):
    """Create a new session."""
    sessions_dir = sessions_dir_for_data_dir(ws_dir)
    channel = (request.channel or "web").strip().lower()
    if channel not in API_CREATE_CHANNEL_IDS:
        raise HTTPException(status_code=400, detail=f"不支持的会话通道：{channel}")
    try:
        session = SessionStore.create_new_session(
            sessions_dir, request.name,
            metadata=marker_metadata(channel),
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create session: {e}")

    publish_session_changed(workspace_uuid, session.session_id, "created")
    return session.to_dict()
def _ensure_session_owned(session_dir: Path) -> None:
    """服务端 owner 校验；未归属的旧会话放行，明确属于他人的拒绝。"""
    meta = read_meta(session_dir)
    state = is_mine(meta.get("metadata") or {})
    if state is False:
        label = owner_label(meta.get("metadata") or {})
        raise HTTPException(
            status_code=403,
            detail=f"这是 {label or '其他节点'} 的会话；请先创建副本再修改",
        )
def _purge_session(workspace_uuid: str, session_id: str, sessions_dir: Path) -> None:
    """停止并摘除会话编排/队列/runner，再删目录（实现见 core.session.session_purge）。"""
    from core.session.session_purge import purge_session

    purge_session(workspace_uuid, session_id, sessions_dir)
@router.delete("/api/workspaces/{workspace_uuid}/sessions/{session_id}",
               dependencies=[Depends(teen_guard("session_delete", hard=True))])
async def delete_session(workspace_uuid: str, session_id: str, ws_dir: Path = Depends(require_workspace_data_dir)):
    """Delete a session."""
    validate_session_id(session_id)
    session_dir = sessions_dir_for_data_dir(ws_dir) / session_id
    if not session_dir.exists():
        raise HTTPException(status_code=404, detail="Session not found")
    _ensure_session_owned(session_dir)

    # cleanup 会 save，必须在目录还在时摘除 runner。
    # 磁盘 cleanup/save 属阻塞操作，丢线程池执行。
    await asyncio.to_thread(_purge_session, workspace_uuid, session_id, sessions_dir_for_data_dir(ws_dir))
    publish_session_changed(workspace_uuid, session_id, "deleted")
    return {"success": True}
@router.post("/api/workspaces/{workspace_uuid}/sessions/{session_id}/rename")
async def rename_session(workspace_uuid: str, session_id: str, request: RenameSessionRequest, ws_dir: Path = Depends(require_workspace_data_dir)):
    """Rename a session (atomic write)."""
    validate_session_id(session_id)
    session_dir = sessions_dir_for_data_dir(ws_dir) / session_id
    require_session_dir(session_dir)
    _ensure_session_owned(session_dir)

    now = now_str()
    key = session_key(workspace_uuid, session_id)

    try:
        runner = registry.get(key)
        if runner:
            # runner 已加载：改内存后必须立即落盘——列表/其他页面按 meta.json
            # 重拉，不 save 会读到旧名（重启后重命名也会丢）
            runner.session.rename(request.name)
            # 用户手打的名字：自动标题此后永久让位（core.session.session.can_auto_title）
            runner.session.metadata["title_source"] = TITLE_SOURCE_USER
            runner.session.save(force=True)
            publish_session_changed(workspace_uuid, session_id, "renamed")
            return {"success": True}

        meta = read_meta(session_dir)
        meta["name"] = request.name
        metadata = meta.setdefault("metadata", {})
        metadata["updated_at"] = now
        metadata["title_source"] = TITLE_SOURCE_USER
        atomic_write_json(session_dir / META_FILE, meta)
        publish_session_changed(workspace_uuid, session_id, "renamed")
        return {"success": True}
    except Exception as e:
        logger.error(f"Failed to rename session {session_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to rename session")
def _set_session_hidden_state(
    workspace_uuid: str, session_id: str, session_dir: Path, hidden: bool,
) -> None:
    """统一隐藏/恢复会话：内存有 runner 走 session.set_hidden，否则改 meta.json。"""
    key = session_key(workspace_uuid, session_id)
    runner = registry.get(key)
    if runner:
        runner.session.set_hidden(hidden)
        return
    meta = read_meta(session_dir)
    meta.setdefault("metadata", {})["hidden"] = hidden
    meta["metadata"]["updated_at"] = now_str()
    atomic_write_json(session_dir / META_FILE, meta)
@router.post("/api/workspaces/{workspace_uuid}/sessions/{session_id}/hidden")
async def set_session_hidden(workspace_uuid: str, session_id: str, request: SetHiddenRequest, ws_dir: Path = Depends(require_workspace_data_dir)):
    """Set session hidden status.

    青少年模式 deny_hide：隐藏会让会话在列表中消失（家长看不到），默认禁止。
    """
    tm = get_teen_mode()
    if request.hidden and tm.policy().get("deny_hide") and not tm.is_unlocked():
        tm.audit("deny", action="session_hide", target=session_id, source="web")
        tm.record_denied("session_hide")
        raise HTTPException(status_code=403, detail=deny_message("session_hide"))
    validate_session_id(session_id)
    session_dir = sessions_dir_for_data_dir(ws_dir) / session_id
    require_session_dir(session_dir)
    _ensure_session_owned(session_dir)

    try:
        await asyncio.to_thread(
            _set_session_hidden_state, workspace_uuid, session_id, session_dir, request.hidden
        )
        return {"success": True}
    except Exception as e:
        logger.error(f"Failed to set hidden status for session {session_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to set hidden status")
@router.post("/api/workspaces/{workspace_uuid}/sessions/batch")
async def batch_session_operation(workspace_uuid: str, request: BatchSessionRequest, ws_dir: Path = Depends(require_workspace_data_dir)):
    """Batch operations on sessions: hide, unhide, or delete.

    青少年模式：delete 为硬禁（解锁也不放行）；hide 受 deny_hide 策略约束。
    """
    tm = get_teen_mode()
    if request.action == "delete":
        tm.ensure_allowed("session_delete", hard=True)
    elif request.action == "hide" and tm.policy().get("deny_hide") and not tm.is_unlocked():
        tm.audit("deny", action="session_hide", source="web")
        tm.record_denied("session_hide")
        raise HTTPException(status_code=403, detail=deny_message("session_hide"))

    sessions_dir = sessions_dir_for_data_dir(ws_dir)
    results = []

    for session_id in request.session_ids:
        if not _SAFE_ID_RE.match(session_id):
            results.append({"session_id": session_id, "success": False, "error": "Invalid session_id format"})
            continue
        session_dir = sessions_dir / session_id
        index_file = session_dir / INDEX_FILE
        if not index_file.exists():
            results.append({"session_id": session_id, "success": False, "error": "Not found"})
            continue
        try:
            meta = read_meta(session_dir)
            if is_mine(meta.get("metadata") or {}) is False:
                results.append({
                    "session_id": session_id,
                    "success": False,
                    "error": f"属于 {owner_label(meta.get('metadata') or {}) or '其他节点'}",
                })
                continue
        except Exception:
            pass

        try:
            if request.action == "delete":
                await asyncio.to_thread(
                    _purge_session, workspace_uuid, session_id, sessions_dir
                )
                publish_session_changed(workspace_uuid, session_id, "deleted")
                results.append({"session_id": session_id, "success": True})
            elif request.action in ("hide", "unhide"):
                await asyncio.to_thread(
                    _set_session_hidden_state,
                    workspace_uuid, session_id, session_dir,
                    request.action == "hide",
                )
                results.append({"session_id": session_id, "success": True})
            else:
                results.append({"session_id": session_id, "success": False, "error": f"Unknown action: {request.action}"})
        except Exception as e:
            logger.error(f"Batch operation failed for session {session_id}: {e}")
            results.append({"session_id": session_id, "success": False, "error": str(e)})

    return {"success": True, "results": results}
@router.get("/api/workspaces/{workspace_uuid}/sessions/{session_id}/executions")
async def list_executions(workspace_uuid: str, session_id: str, ws_dir: Path = Depends(require_workspace_data_dir)):
    """List all sub-agent executions for a session."""
    validate_session_id(session_id)
    sessions_dir = sessions_dir_for_data_dir(ws_dir)
    require_session_dir(sessions_dir / session_id)
    sm = await asyncio.to_thread(SessionStore.load_session, session_id, sessions_dir)
    if not sm:
        raise HTTPException(status_code=404, detail="Session not found")

    logs = sm.agent_logs.list_agent_logs()
    for log in logs:
        log["stats"] = (log.get("metadata") or {}).get("stats") or {}
    return {"executions": logs}
@router.get("/api/workspaces/{workspace_uuid}/sessions/{session_id}/executions/{exec_id}")
async def get_execution(workspace_uuid: str, session_id: str, exec_id: str, ws_dir: Path = Depends(require_workspace_data_dir)):
    """Get a specific sub-agent execution log with full messages."""
    validate_session_id(session_id)
    validate_exec_id(exec_id)
    sessions_dir = sessions_dir_for_data_dir(ws_dir)
    require_session_dir(sessions_dir / session_id)
    sm = await asyncio.to_thread(SessionStore.load_session, session_id, sessions_dir)
    if not sm:
        raise HTTPException(status_code=404, detail="Session not found")

    payload = sm.agent_logs.load_execution(exec_id)
    if not payload:
        # 工作流旧运行：没有写 exec 日志，但 exec_id 就是步骤会话 id
        payload = _step_session_execution(exec_id, sessions_dir)
    if not payload:
        raise HTTPException(status_code=404, detail="Execution not found")

    # 从外部文件按需注入工具结果内容（前端渲染需要）；
    # 同步读多文件，放线程池避免阻塞事件循环（审查 P2）
    exec_dir = sessions_dir / session_id / exec_id
    # 工作流步骤：消息与工具输出文件都在步骤自己的会话目录，exec_id 即步骤会话 id
    meta = payload.get("metadata") or {}
    step_session_id = str(meta.get("step_session_id") or "")
    if step_session_id:
        step_dir = sessions_dir / step_session_id
        if step_dir.is_dir():
            exec_dir = step_dir
    await asyncio.to_thread(
        _resolve_tool_results_for_session, payload["messages"], exec_dir, workspace_uuid,
        True,  # 执行记录详情：完整内容，不做 UI 显示截断
    )
    workflow_id = str(meta.get("workflow_id") or "")
    if workflow_id:
        payload["messages"] = await asyncio.to_thread(
            redact_workflow_secrets, payload["messages"], workspace_uuid,
            {"workflow": {"workflow_id": workflow_id}})

    return payload

