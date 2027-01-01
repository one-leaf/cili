"""Chat / SSE 流 / Runner 控制 路由域（ask_user 答案处理见 routes_ask_user）。"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import core.session.session_control as session_control
from core.approval.approval_cards import find_pending_ask_user
from core.attachment_context import attachment_messages
from core.compression import count_messages_tokens, count_prompt_overhead
from core.config import load_config
from core.context_budget import compute_budget, measure_context
from core.editor_context import expand_file_mentions
from core.event_bus import get_event_bus
from core.media.image_pipeline import (
    DEFAULT_MAX_BYTES,
    collect_image_keys,
    normalize_base64_image,
    project_images_for_request,
    save_image_payload,
)
from core.paths import sessions_dir_for_data_dir
from core.prompt.context_report import build_context_report
from core.session import baseline
from core.session.session import (
    SessionStore,
    is_real_user_input,
    read_meta,
    session_key,
)
from core.session.session_format import BASELINE_FILE
from core.session.session_owner import is_mine, owner_label
from core.session_runner_runtime.conversation import ConversationStore
from core.session_runner_runtime.executor import estimate_request_body_size
from core.stream_executor import get_stream_executor
from core.teen.teen_mode import TeenModeDenied, get_teen_mode
from core.tool_output import read_tool_output_chunk, resolve_tool_results_for_context
from core.turn.turn_dispatch import PreparedTurn, prepare_turn
from core.turn.turn_queue import QueuedTurn, QueueError, merge_queued_turns, turn_queue
from core.workflows.sessions import (
    PANEL_WORKFLOW_MISSING_MESSAGE,
    panel_workflow_missing,
)
from core.ws.workspaces import get_workspace_cwd, get_workspace_sessions_dir
from web import presence
from web.deps import (
    _SAFE_ID_RE,
    _claim_session_run,
    _get_or_create_runner,
    _is_session_idle,
    _release_session_run,
    registry,
    require_session_dir,
    require_workspace_data_dir,
    teen_guard,
    validate_session_id,
    validate_workspace_uuid,
)
from web.turn_runner import _delivery_payload, _start_pump, start_turn

router = APIRouter()

# 后台恢复任务的强引用集合（asyncio 只持弱引用，见 resume_mailbox）
_resume_tasks: set[asyncio.Task] = set()


def _persist_command_exchange(sm, session_key: str, content: str, reply: str) -> None:
    """信息类命令（/help）落盘 user/assistant 两条消息。

    仅在会话空闲时写：运行中的 runner 循环正在改写同一份 messages，并发
    add_message 会打乱消息顺序。这里不认领会话 —— 控制类命令（/stop）
    需要能在运行中生效，不能因为它们而阻塞。
    """
    if sm is None or not _is_session_idle(session_key):
        return
    sm.add_message("user", content, flush=False)
    sm.add_message("assistant", [{"type": "text", "text": reply}], flush=False)
    sm.save()


logger = logging.getLogger(__name__)


# ---------- Models ----------

class SendMessageRequest(BaseModel):
    content: str
    images: list[dict] | None = None  # [{ "data": "base64...", "media_type": "image/png" }]
    # 附件列表：[{path, selection:{startLine,endLine,text}|null, media_type}]（预览选区与 Ctrl+V 上传统一）
    attachments: list[dict] | None = None
    # 前端幂等键：同 client_id 重复提交返回原排队项（网络重试不重复排队）
    client_id: str | None = None


class QueueRequest(BaseModel):
    content: str = ""
    images: list[dict] | None = None
    attachments: list[dict] | None = None
    client_id: str | None = None


class StopRequest(BaseModel):
    """停止作用域：turn = 红方块；background = 黄方块/徽标。"""
    scope: Literal["turn", "background", "session"] = "turn"


class ForkSessionRequest(BaseModel):
    next_steps: str = ""
    label: str | None = None


class RevertRequest(BaseModel):
    msg_id: str  # 要撤销到的消息 ID


class SetModelRequest(BaseModel):
    model_ref: str  # "provider/模型键"，空字符串表示清除覆盖、回退角色默认


def _get_session(workspace_uuid: str, session_id: str) -> SessionStore | None:
    """Load a SessionStore for the given session (lightweight, no master runner)."""
    sessions_dir = get_workspace_sessions_dir(workspace_uuid)
    if not sessions_dir.exists():
        return None
    return SessionStore.load_session(session_id, sessions_dir)


def _runner_prompt_overhead(runner) -> dict | None:
    """当前基线 overhead 明细（system/tools/user_blocks）；测试替身缺能力时回退旧口径。"""
    try:
        rec = None
        for name in ("last_baseline_for_aux", "baseline_for_aux", "ephemeral_baseline_record"):
            fn = getattr(runner, name, None)
            if not callable(fn):
                continue
            try:
                candidate = fn()
            except Exception:
                candidate = None
            if baseline.is_valid_record(candidate):
                rec = candidate
                break
        if rec is not None:
            info = baseline.overhead_breakdown(rec["state"])
            return {**info, "baseline_id": str(rec.get("id") or "")}
        build = getattr(runner, "_build_system_prompt", None)
        if not callable(build):
            return None
        system_text = "\n".join(build())
        info = count_prompt_overhead(system_text, getattr(runner, "tool_schemas", None))
        return {**info, "baseline_context_tokens": 0, "baseline_id": ""}
    except Exception:
        return None


def _model_payload(config, sm: SessionStore | None) -> dict:
    """当前会话模型 + 全部可选模型（供输入框下拉框）。"""
    refs = config.available_refs()
    available = []
    for ref in refs:
        try:
            name = config.resolve_model(ref).name or ref
        except Exception:
            name = ref
        available.append({"ref": ref, "name": name})
    try:
        default_ref = config.role_refs().get("master") or ""
    except Exception:
        default_ref = refs[0] if refs else ""
    saved_ref = ""
    if sm is not None and isinstance(getattr(sm, "metadata", None), dict):
        raw = sm.metadata.get("model_ref")
        if isinstance(raw, str) and raw.strip():
            saved_ref = raw.strip()
    current_ref = saved_ref if saved_ref in refs else default_ref
    current_name = next(
        (item["name"] for item in available if item["ref"] == current_ref),
        current_ref,
    )
    return {"current_ref": current_ref, "current_name": current_name, "available": available}


def _count_user_turns(messages: list[dict]) -> int:
    """真实用户轮数：按 is_real_user_input 判定，messages[0]（block 数组）也计一轮。"""
    return sum(1 for m in messages if is_real_user_input(m))


@router.get("/api/workspaces/{workspace_uuid}/sessions/{session_id}/model")
async def get_session_model(
    workspace_uuid: str,
    session_id: str,
    _ws_dir: Path = Depends(require_workspace_data_dir),
):
    """读取会话当前模型与全部可选模型。"""
    validate_session_id(session_id)
    sm = await asyncio.to_thread(_get_session, workspace_uuid, session_id)
    if sm is None:
        raise HTTPException(404, "Session not found")
    return _model_payload(load_config(), sm)


@router.post("/api/workspaces/{workspace_uuid}/sessions/{session_id}/model")
async def set_session_model(
    workspace_uuid: str,
    session_id: str,
    request: SetModelRequest,
    _ws_dir: Path = Depends(require_workspace_data_dir),
):
    """切换会话模型（会话级覆盖，不修改全局配置）。"""
    validate_session_id(session_id)
    config = load_config()
    ref = request.model_ref.strip()
    refs = config.available_refs()
    if ref and ref not in refs:
        raise HTTPException(400, f"未知模型引用: {ref}")

    key = session_key(workspace_uuid, session_id)
    runner = registry.get(key)
    if runner is not None:
        checker = getattr(runner, "is_running", None)
        if callable(checker) and checker():
            raise HTTPException(409, "会话正在运行，无法切换模型")
    if runner is not None:
        sm = runner.session
    else:
        sm = await asyncio.to_thread(_get_session, workspace_uuid, session_id)
    if sm is None:
        raise HTTPException(404, "Session not found")

    sm.set_model_ref(ref or None)
    await asyncio.to_thread(sm.save)

    if runner is not None:
        target_ref = ref or _model_payload(config, sm)["current_ref"]
        setter = getattr(runner, "set_model", None)
        if callable(setter) and target_ref:
            try:
                setter(target_ref)
            except (ValueError, RuntimeError) as e:
                raise HTTPException(400, str(e))
    return _model_payload(config, sm)


def _turn_input_context(workspace_uuid: str, key: str, runner=None):
    """发送/入队共用的入参上下文：返回 ``(uploads_dir, image_config)``。

    优先取已注册 runner 的 cwd/config；未运行（或入队时尚未建 runner）则按
    工作区目录与全局配置构造，保证排队消息与直接发送落盘位置一致。
    """
    if runner is None:
        runner = registry.get(key)
    config = getattr(runner, "config", None) if runner is not None else None
    if config is None:
        config = load_config()
    cwd = str(getattr(runner, "cwd", "") or "") if runner is not None else ""
    if not cwd:
        cwd = get_workspace_cwd(workspace_uuid)
    uploads_dir = Path(cwd) / "uploads" if cwd else None
    return uploads_dir, getattr(config, "images", None)


def _build_user_input(content: str, images: list[dict] | None = None,
                      *, uploads_dir: Path | None = None,
                      image_config=None) -> Any:
    """文本 + 文件提及 → 真实用户消息的 runner 入参。

    图片入参不再构造顶层 image 块（见 ``_save_request_image_attachments`` 转存
    uploads 后走独立附件消息）；附件（当前文件/选区/上传文件）同样各自成一条
    user attachment 消息，见 ``_build_attachment_messages``。
    """
    workspace_dir = uploads_dir.parent if uploads_dir is not None else None
    mention_blocks = expand_file_mentions(content, workspace_dir)
    if not mention_blocks:
        return content
    blocks: list[dict] = []
    # 正文块在前（与 core/multimodal.py 同序）：会话列表预览取第一个文本块，
    # 正文在前才不会被提及块抢走。空正文不写空文本块（provider 拒绝空 text block）。
    if content:
        blocks.append({"type": "text", "text": content, "_valid": True})
    blocks.extend(mention_blocks)
    return blocks


def _save_request_image_attachments(
    images: list[dict] | None, *,
    uploads_dir: Path | None = None,
    image_config=None,
) -> list[dict]:
    """``images`` 入参（base64）→ 归一化存 ``uploads/``，返回附件条目列表。"""
    if not images or uploads_dir is None:
        return []
    import base64 as _base64

    workspace_dir = uploads_dir.parent
    max_dimension = int(getattr(image_config, "max_dimension", 4096) or 4096)
    request_target = int(
        getattr(image_config, "request_image_max_bytes", DEFAULT_MAX_BYTES)
        or DEFAULT_MAX_BYTES
    )
    raw_target = max(1, min(request_target, DEFAULT_MAX_BYTES))
    jpeg_quality = int(getattr(image_config, "jpeg_quality", 85) or 85)
    items: list[dict] = []
    for img in images or []:
        if not isinstance(img, dict):
            continue
        media_type = str(img.get("media_type") or "image/png")
        data = str(img.get("data") or "")
        if not data:
            continue
        payload: bytes | None = None
        width: int | None = None
        height: int | None = None
        normalized = normalize_base64_image(
            data, media_type,
            max_dimension=max_dimension, max_bytes=raw_target,
            jpeg_quality=jpeg_quality,
        )
        if normalized is not None:
            _b64, media_type, payload, width, height = normalized
        else:
            try:
                payload = _base64.b64decode(data)
            except Exception:  # noqa: BLE001 —— 非法 base64 跳过
                continue
        if not payload:
            continue
        saved = save_image_payload(
            payload, media_type, uploads_dir,
            workspace_dir=workspace_dir, prefix="paste",
            width=width, height=height,
        )
        items.append({
            "path": saved["path"],
            "media_type": media_type,
            "source": "upload",
        })
    return items


def _build_combined_attachment_messages(
    attachments: list[dict] | None, images: list[dict] | None,
    *, uploads_dir: Path | None = None,
    image_config=None,
) -> list[dict]:
    image_items = _save_request_image_attachments(
        images, uploads_dir=uploads_dir, image_config=image_config,
    )
    return _build_attachment_messages([*(attachments or []), *image_items])


def _build_attachment_messages(attachments: list[dict] | None) -> list[dict]:
    """编辑器当前文件 / 选区 / 上传文件 → 独立 user attachment 消息。"""
    return attachment_messages(attachments)


# ----- Tool Output Streaming -----

_MAX_STREAM_CHUNK = 256 * 1024


def _read_tool_output_chunk(
    session_dir: Path,
    tool_use_id: str,
    offset: int,
    *,
    workspace_uuid: str = "",
    key: str = "",
) -> dict:
    """读取工具输出增量（实现见 core.tool_output）。"""
    return read_tool_output_chunk(
        session_dir, tool_use_id, offset, _MAX_STREAM_CHUNK,
        workspace_uuid=workspace_uuid, key=key,
    )


@router.get("/api/workspaces/{workspace_uuid}/sessions/{session_id}/stream/{tool_use_id}")
async def stream_tool_output(
    workspace_uuid: str,
    session_id: str,
    tool_use_id: str,
    offset: int = 0,
    ws_dir: Path = Depends(require_workspace_data_dir),
):
    """读取工具输出文件的新增内容，供前端轮询实时显示。

    文件命名格式为 {tool_use_id}_{tool_name}.txt，此接口通过 glob 匹配查找。

    Args:
        tool_use_id: 工具调用 ID（文件名的前缀部分）
        offset: 从第几个字节开始读取（前端记录上次位置）

    Returns:
        {content: 新内容, offset: 新位置, exists: 文件是否存在}
    """
    # 安全检查：tool_use_id 只允许字母、数字、下划线、短横线
    if not _SAFE_ID_RE.match(tool_use_id):
        raise HTTPException(status_code=400, detail="Invalid tool_use_id")
    validate_session_id(session_id)

    sessions_dir = sessions_dir_for_data_dir(ws_dir)
    session_dir = sessions_dir / session_id
    if not session_dir.exists():
        raise HTTPException(status_code=404, detail="Session not found")

    try:
        return await asyncio.to_thread(
            _read_tool_output_chunk,
            session_dir,
            tool_use_id,
            offset,
            workspace_uuid=workspace_uuid,
            key=session_id,
        )
    except Exception as e:
        logger.warning(f"Failed to read stream file for {tool_use_id}: {e}")
        return {"content": "", "offset": offset, "exists": True}


# ----- Global Event Stream -----

@router.get("/api/events")
async def stream_global_events(workspace_uuid: str = "", request: Request = None):
    """全局 SSE 事件流：一个页面一条连接，收全工作区事件。

    订阅只按 ``workspace_uuid`` 过滤，不再按当前会话过滤；前端按事件里的
    ``session_id`` 路由到虚拟表。EventSource 只支持 GET，鉴权走 ?token= 查询参数
    （check_access_control 中间件支持）。

    流首帧是 ``hello``（boot_id/version）与 ``retry: 3000``；连接期间同时维护
    本机 presence（服务器重启时据此判断已有页面、避免新开标签页）。
    """
    if workspace_uuid:
        validate_workspace_uuid(workspace_uuid)

    # 青少年模式：指定工作区时同样要过工作区守卫；未指定时按白名单过滤。
    teen = get_teen_mode()
    if workspace_uuid:
        teen.guard_workspace(workspace_uuid, source="web_sse")
    teen_filter: set[str] | None = None
    if teen.is_enabled() and not workspace_uuid:
        from web.deps import _list_all_workspaces
        teen_filter = {ws["uuid"] for ws in _list_all_workspaces()
                       if teen.workspace_access(ws["uuid"]) == "allow"}

    client_host = ""
    if request is not None and getattr(request, "client", None):
        client_host = request.client.host or ""

    event_queue: queue.Queue[dict] = queue.Queue(maxsize=512)
    bus = get_event_bus()
    bus.subscribe(event_queue, workspace_uuid or None)

    async def generate():
        # 在生成器启动时才登记 presence：与 finally 里的注销形成原子的一对。
        # 若登记放在路由里，连接在 body 迭代开始前被丢弃时会永久多一个计数
        # （has_local_client 一直为真）。
        presence.register(client_host)
        try:
            # retry 字段：连接被服务端拒绝/断开后，浏览器按此间隔自动重连
            yield "retry: 3000\n\n"
            yield "data: " + json.dumps({
                "type": "hello",
                "boot_id": presence.BOOT_ID,
                "version": presence.app_version(),
            }, ensure_ascii=False) + "\n\n"
            presence.touch()
            while True:
                try:
                    # 走专用池：长驻的 SSE 流不得占用默认 executor，否则请求期
                    # 短任务（如会话列表）会被饿死（见 core/stream_executor）
                    event = await asyncio.get_running_loop().run_in_executor(
                        get_stream_executor(), event_queue.get, True, 15
                    )
                    # 收件箱变更是不含内容的全局信号，需放行给前端触发重拉；
                    # 数据本身由 /api/inbox 按工作区白名单过滤。
                    if (
                        teen_filter is not None
                        and event.get("type") != "inbox_changed"
                        and event.get("workspace_uuid") not in teen_filter
                    ):
                        continue
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                except queue.Empty:
                    # 心跳（SSE 注释行，客户端忽略），防中间代理空闲断连；
                    # 顺带刷新 presence，服务器重启时据此快速判定已有页面
                    presence.touch()
                    yield ": keepalive\n\n"
        finally:
            presence.unregister(client_host)
            bus.unsubscribe(event_queue)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ----- Chat -----

@router.post("/api/workspaces/{workspace_uuid}/sessions/{session_id}/messages")
async def send_message(workspace_uuid: str, session_id: str, request: SendMessageRequest):
    """投递一条消息：入队/认领后立即返回 ack，回合在后台执行。"""
    content = request.content.strip()
    if not content and not getattr(request, "images", None) and not getattr(request, "attachments", None):
        raise HTTPException(status_code=400, detail="消息不能为空")

    # 信息类命令不产生回合，直接落盘并返回 ack。
    if content == "/help":
        help_text = """**特殊命令：**

- `/help` - 显示本帮助信息

**工具使用：**
直接描述你要完成的任务即可，AI 会自动选择合适的工具。
"""
        sm = _get_session(workspace_uuid, session_id)
        _persist_command_exchange(sm, session_key(workspace_uuid, session_id), content, help_text)
        return {
            "accepted": True,
            "kind": "help",
            "session_id": session_id,
            "text": help_text,
        }

    # 青少年模式：时长用尽 / 时段外禁止发送新消息（进行中的回合跑到结束）。
    try:
        get_teen_mode().check_send_allowed()
    except TeenModeDenied as e:
        raise HTTPException(status_code=403, detail=str(e)) from e

    runner = await _get_or_create_runner(workspace_uuid, session_id)
    key = session_key(workspace_uuid, session_id)
    if is_mine(getattr(runner.session, "metadata", {}) or {}) is False:
        owner = owner_label(getattr(runner.session, "metadata", {}) or {}) or "其他节点"
        raise HTTPException(
            status_code=403,
            detail=f"这是 {owner} 的会话；请先创建副本再发送",
        )
    if panel_workflow_missing(workspace_uuid, getattr(runner.session, "metadata", None)):
        raise HTTPException(
            status_code=409, detail=PANEL_WORKFLOW_MISSING_MESSAGE,
        )

    # 新流程：工具线程原地挂起的待答提问仍在运行，输入框文本作为答案直接结算到 hub，
    # 不认领回合、不追加新消息（原调用被唤醒后继续同回合）。
    if content:
        from core.pending.lookup import live_pending
        from core.turn.pending_dispatch import (
            PendingRequestError,
            resolve_request_via_hub,
        )

        hub = live_pending(runner)
        head_id = hub.head_request_id() if hub is not None else None
        head = hub.get(head_id) if (hub is not None and head_id) else None
        if head is not None and head.kind == "question":
            try:
                resolved = await asyncio.to_thread(
                    resolve_request_via_hub, hub, head_id,
                    text=content, source="user",
                )
            except PendingRequestError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except Exception as exc:  # noqa: BLE001 —— 已结算/竞争
                from core.pending import AlreadyHandled, HandlerFailed, PendingNotFound
                if isinstance(exc, PendingNotFound | AlreadyHandled):
                    raise HTTPException(
                        status_code=409,
                        detail={"code": "already_handled", "message": "该卡片已被其他页面处理"},
                    ) from exc
                if isinstance(exc, HandlerFailed):
                    raise HTTPException(
                        status_code=500,
                        detail={"code": "settle_failed", "message": "保存决议失败，请重试"},
                    ) from exc
                raise
            return {
                "accepted": True,
                "queued": False,
                "mode": "pending_answer",
                "request_id": head_id,
                "outcome": resolved.outcome,
            }

    # 本轮是「普通消息」还是「ask_user 的答案」——判定与注入逻辑在 core.turn.turn_dispatch
    # （接口无关，Web 与 QQ 共用）。多模态入参在这里构造好一并传入。
    uploads_dir, image_config = _turn_input_context(workspace_uuid, key, runner)
    user_input: Any = _build_user_input(
        content, getattr(request, "images", None),
        uploads_dir=uploads_dir,
        image_config=image_config,
    )
    extra_messages = _build_combined_attachment_messages(
        getattr(request, "attachments", None),
        getattr(request, "images", None),
        uploads_dir=uploads_dir,
        image_config=image_config,
    )
    client_id = getattr(request, "client_id", None)

    # 待答 ask_user：本次输入是「答案」，不排队（设计 §3.5：避免排队消息
    # 被误当成问题答案；输入框文本仍走 prepare_turn 的答案分流）
    pending_ask = find_pending_ask_user(runner.session) if content else None

    if pending_ask:
        if not _claim_session_run(key):
            raise HTTPException(
                status_code=409,
                detail={"code": "busy", "message": "当前会话正在执行中，请等待完成后再发送消息"},
            )
        try:
            prepared = prepare_turn(runner, content=content, user_input=user_input)
            # 答案分流（resume）不写新 user 消息，附件随之丢弃（与旧行为一致）
            prepared.extra_messages = extra_messages
            start_turn(runner, prepared, key)
        except Exception:
            _release_session_run(key)
            raise
        return {"accepted": True, "queued": False, "mode": "resume"}

    # 普通消息：先入队再尝试启动——运行中不报错，「接收」与「执行」解耦。
    try:
        item = turn_queue.enqueue(key, QueuedTurn(
            item_id="",
            content=content,
            user_input=user_input,
            interface="web",
            client_id=client_id,
            has_images=bool(getattr(request, "images", None)),
            extra_messages=extra_messages,
        ))
    except QueueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e

    if not _claim_session_run(key):
        # 其他客户端 / 目标循环持有执行权：消息留在队列，由持权回合在
        # 安全边界投递，或回合结束后由后台泵启动。
        _start_pump(key)
        return {
            "accepted": True,
            "queued": True,
            "item": item.preview(),
            "queue_paused": turn_queue.is_paused(key),
        }

    try:
        items = turn_queue.drain_batch(key)
        if not items:
            # 暂停态（并发的 /stop）：不启动，释放认领，消息留在队列
            _release_session_run(key)
            return {
                "accepted": True,
                "queued": True,
                "item": item.preview(),
                "queue_paused": True,
            }

        merged_input, merged_meta, merged_extra = merge_queued_turns(items)
        prepared = PreparedTurn(runner=runner, mode="run",
                                user_input=merged_input, meta=merged_meta,
                                extra_messages=merged_extra)
        default_sink = getattr(runner, "default_sink", None)
        if default_sink is not None:
            default_sink.on_user_message(_delivery_payload(items))
        start_turn(runner, prepared, key)
    except Exception:
        _release_session_run(key)
        raise

    return {"accepted": True, "queued": False, "item": item.preview()}


@router.post("/api/workspaces/{workspace_uuid}/sessions/{session_id}/stop")
async def stop_runner(workspace_uuid: str, session_id: str,
                      request: StopRequest | None = None):
    """两级停止：turn = 只停 master（红方块）；background = 停全部后台（黄方块）。

    队列不暂停：排队项由泵继续。``background`` 不要求 master runner 已加载，
    因此刷新后/其他标签页也能停后台。
    """
    key = session_key(workspace_uuid, session_id)
    scope = request.scope if request is not None else "turn"

    if scope == "background":
        stopped = await asyncio.to_thread(
            session_control.stop_background, workspace_uuid, session_id
        )
        return {
            "success": stopped > 0,
            "message": f"已停止 {stopped} 个后台任务" if stopped else "没有可停止的后台任务",
            "stopped": {"turn": False, "background": stopped},
        }

    if scope == "session":
        result = await asyncio.to_thread(
            session_control.stop_session, workspace_uuid, session_id
        )
        total = int(result["turn"]) + int(result["background"])
        return {
            "success": total > 0,
            "message": "已停止当前会话全部活动" if total else "没有可停止的任务",
            "stopped": result,
        }

    # scope == "turn"
    if key not in registry:
        return {"success": False, "message": "没有正在运行的 master runner",
                "stopped": {"turn": False, "background": 0}}

    runner = registry.get(key)
    is_running = getattr(runner, "is_running", None)
    runner_running = bool(is_running()) if callable(is_running) else False
    if runner_running:
        stopper = getattr(runner, "stop", None)
        if callable(stopper):
            stopper()
        return {"success": True, "message": "已发送停止信号",
                "stopped": {"turn": True, "background": 0}}

    return {"success": False, "message": "master runner 当前未在运行",
            "stopped": {"turn": False, "background": 0}}


@router.post("/api/workspaces/{workspace_uuid}/sessions/{session_id}/mailbox/resume")
async def resume_mailbox(workspace_uuid: str, session_id: str):
    """恢复后台通知：排空 message_bus 的待处理通知并继续 runner 循环。

    前端在后台子代理完成且 master 空闲时调用；与 ``queue/resume``（用户队列
    解暂停）是两件事。
    """
    key = session_key(workspace_uuid, session_id)

    # Check if session is idle
    if not _is_session_idle(key):
        return {"success": False, "message": "会话正在运行"}

    # Check if there are pending notifications in message_bus
    runner = registry.get(key)
    if not runner:
        return {"success": False, "message": "会话不存在"}

    session_id_check = runner.current_session_id
    if not session_id_check:
        return {"success": False, "message": "会话 ID 不存在"}

    try:
        from core.agent_mailbox import get_agent_mailbox
        mbus = get_agent_mailbox()
        has_unread = mbus.has_unread(session_id_check)
    except Exception as e:
        logger.warning(f"[mailbox] has_unread 检查失败 ({session_id_check}): {e}")
        has_unread = False

    if not has_unread:
        return {"success": False, "message": "没有待处理的通知"}

    # Claim the session
    if not _claim_session_run(key):
        return {"success": False, "message": "无法认领会话"}

    # Run runner in background thread
    async def run_resume():
        def run_runner():
            try:
                # 恢复循环处理后台通知（不追加新用户消息）。
                # 不传 sink：输出走 runner.default_sink（web 层绑定到 /api/events 全局流），
                # 本端点只负责触发，不需要转发流。
                # 显式声明 web：runner 池跨接口共享，不能沿用可能是 QQ/微信的上一次接口。
                runner.resume_from_notification(interface="web")
            except Exception as e:
                logger.error(f"Resume runner error: {e}")
            finally:
                _release_session_run(key)

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(get_stream_executor(), run_runner)

    # 必须持有任务引用：create_task 的返回值若无人引用，任务可能被 GC 回收而中断
    task = asyncio.create_task(run_resume())
    _resume_tasks.add(task)
    task.add_done_callback(_resume_tasks.discard)

    return {"success": True, "message": "已触发继续"}


@router.post("/api/workspaces/{workspace_uuid}/sessions/{session_id}/fork")
async def fork_session(
    workspace_uuid: str,
    session_id: str,
    request: ForkSessionRequest,
    ws_dir: Path = Depends(require_workspace_data_dir),
):
    """Fork the current master session into a sibling session (UI「分支会话」)."""
    validate_session_id(session_id)
    session_dir = sessions_dir_for_data_dir(ws_dir) / session_id
    require_session_dir(session_dir)

    runner = await _get_or_create_runner(workspace_uuid, session_id)
    key = session_key(workspace_uuid, session_id)
    if not _claim_session_run(key):
        raise HTTPException(status_code=409, detail="会话正在运行")

    try:
        runner.set_turn_interface("web")
        result = await asyncio.to_thread(
            runner.fork_session,
            next_steps=request.next_steps.strip(),
            label=request.label,
        )
    finally:
        runner.set_turn_interface(None)
        _release_session_run(key)

    if result.get("status") == "error":
        raise HTTPException(status_code=500, detail=result.get("message") or "fork failed")
    return {
        "session_id": result.get("session_id", ""),
        "name": result.get("name", ""),
        "status": result.get("status", "idle"),
        "mode": result.get("mode", "snapshot"),
        "token_estimate": result.get("token_estimate", 0),
    }


def _revert_message_exists(session, msg_id: str) -> bool:
    """目标消息是否存在（先校验再取消待答，避免非法 msg_id 误杀正在进行的回合）。"""
    for msg in getattr(session, "messages", None) or []:
        if isinstance(msg, dict) and (msg.get("meta") or {}).get("id") == msg_id:
            return True
    session_dir = getattr(session, "session_dir", None)
    if session_dir is not None:
        try:
            from core.session.session import MESSAGES_FILE, read_jsonl

            path = Path(session_dir) / MESSAGES_FILE
            if path.is_file():
                return any(
                    isinstance(line, dict) and str(line.get("id") or "") == msg_id
                    for line in read_jsonl(path)
                )
        except Exception:  # noqa: BLE001 —— 读盘校验失败交给后续 revert 处理
            pass
    return False


@router.post("/api/workspaces/{workspace_uuid}/sessions/{session_id}/revert",
             dependencies=[Depends(teen_guard("message_revert", hard=True))])
async def revert_to_message(workspace_uuid: str, session_id: str, request: RevertRequest, ws_dir: Path = Depends(require_workspace_data_dir)):
    """撤销到指定消息，删除该消息及其后面的所有消息。"""
    key = session_key(workspace_uuid, session_id)
    runner = registry.get(key)
    session_dir = sessions_dir_for_data_dir(ws_dir) / session_id
    meta = runner.session.metadata if runner is not None else read_meta(session_dir).get("metadata", {})
    if is_mine(meta) is False:
        raise HTTPException(
            status_code=403,
            detail=f"这是 {owner_label(meta) or '其他节点'} 的会话；请先创建副本再修改",
        )

    msg_id = request.msg_id

    # 挂起中的待答先校验目标、取消并唤醒，再等待回合收尾；取消后仍运行则拒绝撤销
    if runner is not None:
        from core.pending.lookup import has_live_pending

        if has_live_pending(runner):
            if not _revert_message_exists(runner.session, msg_id):
                raise HTTPException(404, "未找到指定的消息")
            coord = getattr(runner, "_active_tool_coordinator", None)
            busy = getattr(coord, "has_executing_tools", None)
            if callable(busy) and busy():
                # 还有工具在执行：先拒绝，不能为了撤销把正在跑的回合停掉
                raise HTTPException(400, "Runner 正在运行中，无法撤销")
            from core.session.pending_lifecycle import (
                cancel_pending_for_runner,
                wait_runner_idle,
            )

            def _cancel_and_wait() -> None:
                cancel_pending_for_runner(runner, source="revert")
                stop = getattr(runner, "stop", None)
                if callable(stop):
                    try:
                        stop()
                    except Exception:  # noqa: BLE001 —— 停止失败按原运行检查处理
                        pass
                wait_runner_idle(runner, timeout=2.0)

            await asyncio.to_thread(_cancel_and_wait)

    # 如果 runner 存在且正在运行，拒绝操作
    if runner and runner.is_running():
        raise HTTPException(400, "Runner 正在运行中，无法撤销")

    # 优先使用内存中的 runner（revert 会原地截断共享 messages 并物理截断 jsonl）
    if runner:
        try:
            deleted_count = runner.session.revert_to_message(msg_id)
        except ValueError as e:
            raise HTTPException(404, str(e))
    # 如果 runner 不在内存中，直接从磁盘读取并迁移/重建
    else:
        sm = SessionStore(session_id, sessions_dir_for_data_dir(ws_dir))
        if not sm.load():
            raise HTTPException(404, "Session not found")
        try:
            deleted_count = sm.revert_to_message(msg_id)
        except ValueError as e:
            raise HTTPException(404, str(e))

    # 撤销后队列若保留旧消息，下一个边界会把它们又插回来——一并清空
    cleared_queue = turn_queue.clear(key)
    return {"success": True, "deleted_count": deleted_count, "cleared_queue": cleared_queue}


def build_session_status_payload(workspace_uuid: str, session_id: str) -> dict:
    """会话运行状态 + 队列摘要（/status 与定时 SSE 推送共用）。"""
    key = session_key(workspace_uuid, session_id)
    snap = turn_queue.snapshot(key)
    running = False
    runner = registry.get(key)
    if runner is not None:
        checker = getattr(runner, "is_running", None)
        running = bool(checker()) if callable(checker) else False
    activity = session_control.snapshot(workspace_uuid, session_id, running=running)
    return {
        **activity,
        "queue_length": len(snap["items"]),
        "queue_items": snap["items"],
        "queue_paused": snap["paused"],
        "queue_reason": snap["reason"],
    }


@router.get("/api/workspaces/{workspace_uuid}/sessions/{session_id}/status")
async def get_runner_status(workspace_uuid: str, session_id: str):
    """会话运行状态 + 队列摘要（刷新/切会话的界面据此恢复队列条）。"""
    return build_session_status_payload(workspace_uuid, session_id)


def _expand_context_path_images(
    messages: list[dict], session_dir, workspace_dir: str,
) -> None:
    """无 runner 的上下文估算：把 path 图片块展开为与请求投影一致的路径 key。"""
    from core.session.session_format import expand_session_rel

    def expand_block(block) -> None:
        if not isinstance(block, dict):
            return
        if block.get("type") == "image":
            source = block.get("source")
            if isinstance(source, dict) and source.get("type") == "path" and source.get("path"):
                rel = str(source.get("path") or "")
                expanded = expand_session_rel(
                    session_dir, rel, workspace_dir=workspace_dir or None,
                )
                if expanded:
                    meta = block.get("meta")
                    meta = dict(meta) if isinstance(meta, dict) else {}
                    meta["path"] = expanded
                    block["meta"] = meta
            return
        if block.get("type") == "tool_result" and isinstance(block.get("content"), list):
            for sub in block["content"]:
                expand_block(sub)

    for msg in messages:
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            for block in content:
                expand_block(block)


def build_session_context_payload(workspace_uuid: str, session_id: str) -> dict:
    """上下文占用报告：服务端实际占用 + 消息体投影明细 + 三桶累计用量。

    主百分比与剩余额度优先用最后一次主回合请求的实际值（``last_request``）；
    投影口径与自动压缩一致（消息体 + system/tools 估算），图片按真实请求投影。
    只读：有 runner 时复用其请求投影；无 runner 时从存盘消息估算 ——
    不创建 runner、不触发压缩、不落盘。同步实现，调用方负责放入线程。
    """
    validate_session_id(session_id)
    config = load_config()
    key = session_key(workspace_uuid, session_id)
    runner = registry.get(key)
    prompt_overhead = None
    counter = None
    inline_keys: set[str] | None = None
    history_mode = getattr(
        getattr(config, "images", None), "history_mode", "current_turn"
    )

    if runner is not None:
        # 与主循环真实的请求投影同口径（历史图片按引用、工具结果已解析）
        builder = getattr(runner, "build_projected_messages", None)
        messages = builder() if callable(builder) else runner.session.get_valid_messages()
        counter = getattr(runner, "_count_messages_tokens", None)
        context_tokens = (
            counter(messages) if callable(counter) else count_messages_tokens(messages)
        )
        model = getattr(runner, "model", None)
        model_ref = getattr(runner, "model_ref", "") or ""
        sm = getattr(runner, "session", None)
        running_checker = getattr(runner, "is_running", None)
        running = bool(running_checker()) if callable(running_checker) else False
        estimated = False
        prompt_overhead = _runner_prompt_overhead(runner)
    else:
        sm = _get_session(workspace_uuid, session_id)
        if sm is None:
            raise HTTPException(status_code=404, detail="Session not found")
        # 注意：不能用 SessionStore.get_valid_messages()——它会剥掉 output_path /
        # turn_id 等内部 meta，既读不到外置工具输出，也做不了图片投影。这里复用
        # runner 侧「哪些消息进入上下文」的单一定义，保留 meta 后自行投影。
        messages = [
            m for m in sm.messages
            if ConversationStore.is_message_in_context(m)
        ]
        resolve_tool_results_for_context(
            messages,
            sm.session_dir,
            workspace_uuid=workspace_uuid,
            key=session_id,
        )
        try:
            workspace_dir = str(get_workspace_cwd(workspace_uuid) or "")
        except Exception:  # noqa: BLE001 —— 工作区不可解析时保留会话相对路径
            workspace_dir = ""
        _expand_context_path_images(messages, sm.session_dir, workspace_dir)
        if history_mode != "full":
            messages = project_images_for_request(messages, "", force_reference=True)
        inline_keys = set(collect_image_keys(messages))
        context_tokens = count_messages_tokens(messages)
        payload = _model_payload(config, sm)
        model_ref = payload.get("current_ref") or ""
        try:
            model = config.resolve_model(model_ref) if model_ref else None
        except Exception:
            model = None  # 无可用模型配置：max=0、ratio=0，接口仍 200
        running = False
        estimated = True

    max_tokens = int(getattr(model, "max_context_tokens", 0) or 0)
    max_output_tokens = int(getattr(model, "max_output_tokens", 0) or 0) if model is not None else 0
    protocol = getattr(model, "protocol", "") or ""
    metadata = getattr(sm, "metadata", {}) if sm is not None else {}
    if not isinstance(metadata, dict):
        metadata = {}

    # 统一报告：最后一次主回合请求的服务端实际值 + 三桶累计用量。
    # 投影字段继续保留（估算明细 / 压缩阈值用），主百分比优先用服务端实际值。
    report = build_context_report(runner=runner, session=sm, config=config)
    last_request = report.get("last_request")
    usage = report["usage"]
    subagent_message_count = int(
        (report.get("session") or {}).get("subagent_message_count") or 0
    )

    # 无 runner 或测试替身缺方法时：从 baseline.jsonl 最后有效记录重算 overhead；
    # 旧会话无 baseline 时兼容读历史快照 metadata.context_overhead
    if prompt_overhead is None and sm is not None:
        try:
            rec = baseline.read_last_valid_record(
                sm.session_dir / BASELINE_FILE
            )
            if baseline.is_valid_record(rec):
                info = baseline.overhead_breakdown(rec["state"])
                prompt_overhead = {**info, "baseline_id": str(rec.get("id") or "")}
        except Exception:  # noqa: BLE001 —— 基线不可读时退回旧口径
            prompt_overhead = None
    if prompt_overhead is None:
        raw_overhead = metadata.get("context_overhead")
        if isinstance(raw_overhead, dict):
            system_tokens = int(raw_overhead.get("system_prompt_tokens") or 0)
            tool_tokens = int(raw_overhead.get("tool_schema_tokens") or 0)
            block_tokens = int(raw_overhead.get("baseline_context_tokens") or 0)
            prompt_overhead = {
                "system_prompt_tokens": system_tokens,
                "tool_schema_tokens": tool_tokens,
                "baseline_context_tokens": block_tokens,
                "overhead_tokens": int(raw_overhead.get("overhead_tokens") or (
                    system_tokens + tool_tokens + block_tokens
                )),
                "baseline_id": str(raw_overhead.get("baseline_id") or ""),
            }

    total_context_tokens = None
    total_ratio = None
    if prompt_overhead is not None:
        total_context_tokens = context_tokens + int(prompt_overhead["overhead_tokens"])
        if max_tokens > 0:
            total_ratio = round(total_context_tokens / max_tokens, 4)

    # 统一预算口径：usage 锚点 + 增量（无锚点退回全量估算），与执行器触发同源
    budget = None
    budget_fn = getattr(runner, "context_budget", None) if runner is not None else None
    if callable(budget_fn):
        try:
            budget = budget_fn(messages, None)
        except Exception:  # noqa: BLE001 —— 测量失败退回存盘估算
            budget = None
    if budget is None:
        overhead_tokens = (
            int(prompt_overhead["overhead_tokens"]) if prompt_overhead is not None else 0
        )
        epoch = None
        get_state = getattr(sm, "get_context_state", None) if sm is not None else None
        if callable(get_state):
            try:
                epoch = int((get_state() or {}).get("epoch") or 0)
            except Exception:  # noqa: BLE001 —— 会话替身异常时退回 metadata
                epoch = None
        if epoch is None:
            try:
                epoch = int(metadata.get("context_usage_epoch") or 0)
            except (TypeError, ValueError):
                epoch = 0
        server_usage = None
        if sm is not None:
            getter = getattr(sm, "get_server_usage", None)
            if callable(getter):
                try:
                    server_usage = getter()
                except Exception:  # noqa: BLE001 —— 会话替身异常按无锚点处理
                    server_usage = None
        used, source = measure_context(
            messages,
            raw_messages=messages,
            server_usage=server_usage,
            fingerprint=None,
            epoch=epoch,
            overhead=overhead_tokens,
            image_mode=history_mode,
            current_turn_id=(
                str(getattr(runner, "current_turn_id", "") or "")
                if runner is not None else ""
            ),
            force_reference=(runner is None and history_mode != "full"),
            inline_keys=inline_keys if runner is None else None,
            count=counter if callable(counter) else count_messages_tokens,
        )
        budget = compute_budget(used, max_tokens, max_output_tokens, source=source)
    if budget.max_tokens > 0:
        max_tokens = budget.max_tokens

    ratio = round(budget.used / max_tokens, 4) if max_tokens > 0 else 0.0
    compact_ratio = (
        round(budget.compact_line / max_tokens, 4) if max_tokens > 0 else 0.0
    )
    warn_ratio = round(budget.warn_line / max_tokens, 4) if max_tokens > 0 else 0.0
    blocking_ratio = (
        round(budget.block_line / max_tokens, 4) if max_tokens > 0 else 0.0
    )
    if last_request is not None and max_tokens > 0:
        # last_request 仅作展示：按当前窗口重算自身占比，不再覆盖主百分比
        last_request["ratio"] = round(last_request["total_tokens"] / max_tokens, 4)
        # 模型切换后旧请求值按新窗口重算：超 100% 时标注旧值仅参考
        current_name = getattr(model, "name", "") or ""
        if (current_name and last_request.get("model")
                and last_request["model"] != current_name
                and last_request["ratio"] > 1.0):
            last_request["model_changed"] = True
            last_request["note"] = "模型已切换，旧值仅参考"

    return {
        "session_id": session_id,
        "model": {
            "ref": model_ref,
            "name": getattr(model, "name", "") or "",
            "protocol": protocol,
            "max_context_tokens": max_tokens,
        },
        "context_tokens": context_tokens,
        "used_tokens": budget.used,
        "max_context_tokens": max_tokens,
        "ratio": ratio,
        "system_prompt_tokens": (
            prompt_overhead["system_prompt_tokens"] if prompt_overhead is not None else None
        ),
        "tool_schema_tokens": (
            prompt_overhead["tool_schema_tokens"] if prompt_overhead is not None else None
        ),
        "baseline_context_tokens": (
            prompt_overhead.get("baseline_context_tokens", 0)
            if prompt_overhead is not None else None
        ),
        "baseline_id": (
            prompt_overhead.get("baseline_id", "") if prompt_overhead is not None else ""
        ),
        "overhead_tokens": (
            prompt_overhead["overhead_tokens"] if prompt_overhead is not None else None
        ),
        "total_context_tokens": total_context_tokens,
        "total_ratio": total_ratio,
        "overhead_estimated": prompt_overhead is not None,
        "warn_threshold_tokens": budget.warn_line,
        "warn_threshold_ratio": warn_ratio,
        "compact_threshold_tokens": budget.compact_line,
        "compact_threshold_ratio": compact_ratio,
        "blocking_threshold_tokens": budget.block_line,
        "blocking_threshold_ratio": blocking_ratio,
        "output_reserve_tokens": budget.output_reserve,
        "effective_context_tokens": budget.effective_window,
        "soft_context_tokens": budget.compact_line,
        "hard_context_tokens": max_tokens,
        "remaining_tokens": budget.remaining,
        "body_size": estimate_request_body_size(messages),
        "estimated": estimated,
        "running": running,
        "last_request": last_request,
        "stale": bool(report.get("stale")),
        "compacted_at": report.get("compacted_at", ""),
        "thresholds": {
            "max_context_tokens": max_tokens,
            "effective_context_tokens": budget.effective_window,
            "output_reserve_tokens": budget.output_reserve,
            "warn_threshold_tokens": budget.warn_line,
            "compact_threshold_tokens": budget.compact_line,
            "blocking_threshold_tokens": budget.block_line,
            "soft_context_tokens": budget.compact_line,
            "hard_context_tokens": max_tokens,
            "remaining_tokens": budget.remaining,
        },
        "usage": usage,
        "session": {
            "name": getattr(sm, "name", "") or "",
            # 主会话消息数用投影口径；子代理消息数取报告聚合（只读 exec meta）
            "message_count": len(messages) + subagent_message_count,
            "main_message_count": len(messages),
            "subagent_message_count": subagent_message_count,
            "user_turn_count": _count_user_turns(messages),
            "created_at": metadata.get("created_at", ""),
            "updated_at": metadata.get("updated_at", ""),
        },
    }


@router.get("/api/workspaces/{workspace_uuid}/sessions/{session_id}/context")
async def get_session_context(
    workspace_uuid: str,
    session_id: str,
    _ws_dir: Path = Depends(require_workspace_data_dir),
):
    """上下文占用报告（会话加载/切换时的一次性快照；运行中由 SSE 推送更新）。"""
    return await asyncio.to_thread(build_session_context_payload, workspace_uuid, session_id)


# ----- 排队输入（运行中也能发送；队列状态在服务端） -----

@router.post("/api/workspaces/{workspace_uuid}/sessions/{session_id}/queue")
async def enqueue_message(workspace_uuid: str, session_id: str, request: QueueRequest,
                          ws_dir: Path = Depends(require_workspace_data_dir)):
    """仅入队（运行中/空闲都可调用）；队列变更经全局事件流广播。"""
    validate_session_id(session_id)
    session_dir = sessions_dir_for_data_dir(ws_dir) / session_id
    if not session_dir.exists():
        raise HTTPException(status_code=404, detail="Session not found")
    # 与 send_message 同一套归属校验：入队等于给该会话追加输入
    meta = read_meta(session_dir).get("metadata", {}) or {}
    if is_mine(meta) is False:
        owner = owner_label(meta) or "其他节点"
        raise HTTPException(
            status_code=403,
            detail=f"这是 {owner} 的会话；请先创建副本再发送",
        )
    if panel_workflow_missing(workspace_uuid, meta):
        raise HTTPException(
            status_code=409, detail=PANEL_WORKFLOW_MISSING_MESSAGE,
        )
    try:
        get_teen_mode().check_send_allowed()
    except TeenModeDenied as e:
        raise HTTPException(status_code=403, detail=str(e))

    content = (request.content or "").strip()
    # 与 send_message 同口径：附件-only（编辑器选区/上传文件）也是合法消息
    if not content and not getattr(request, "images", None) and not getattr(request, "attachments", None):
        raise HTTPException(status_code=400, detail="消息不能为空")

    key = session_key(workspace_uuid, session_id)
    uploads_dir, image_config = _turn_input_context(workspace_uuid, key)
    try:
        item = turn_queue.enqueue(key, QueuedTurn(
            item_id="",
            content=content,
            user_input=_build_user_input(
                content, request.images,
                uploads_dir=uploads_dir,
                image_config=image_config,
            ),
            interface="web",
            client_id=request.client_id,
            has_images=bool(request.images),
            extra_messages=_build_combined_attachment_messages(
                getattr(request, "attachments", None),
                request.images,
                uploads_dir=uploads_dir,
                image_config=image_config,
            ),
        ))
    except QueueError as e:
        raise HTTPException(status_code=409, detail=str(e))

    _start_pump(key)
    return {"success": True, "item": item.preview(), "queue_paused": turn_queue.is_paused(key)}


@router.get("/api/workspaces/{workspace_uuid}/sessions/{session_id}/queue")
async def get_queue(workspace_uuid: str, session_id: str, ws_dir: Path = Depends(require_workspace_data_dir)):
    """返回队列快照（items / paused / reason）。"""
    validate_session_id(session_id)
    key = session_key(workspace_uuid, session_id)
    snap = turn_queue.snapshot(key)
    return {"success": True, **snap}


@router.delete("/api/workspaces/{workspace_uuid}/sessions/{session_id}/queue/{item_id}")
async def delete_queue_item(workspace_uuid: str, session_id: str, item_id: str,
                            ws_dir: Path = Depends(require_workspace_data_dir)):
    """移除一条排队项。"""
    validate_session_id(session_id)
    if not _SAFE_ID_RE.match(item_id):
        raise HTTPException(status_code=400, detail="Invalid item_id format")
    removed = turn_queue.remove(session_key(workspace_uuid, session_id), item_id)
    return {"success": removed}


@router.post("/api/workspaces/{workspace_uuid}/sessions/{session_id}/queue/clear")
async def clear_queue(workspace_uuid: str, session_id: str, ws_dir: Path = Depends(require_workspace_data_dir)):
    """清空队列（会话运行中也可调用）。"""
    validate_session_id(session_id)
    cleared = turn_queue.clear(session_key(workspace_uuid, session_id))
    return {"success": True, "cleared": cleared}


@router.post("/api/workspaces/{workspace_uuid}/sessions/{session_id}/queue/resume")
async def resume_queue(workspace_uuid: str, session_id: str, ws_dir: Path = Depends(require_workspace_data_dir)):
    """解除暂停并尝试启动下一批（会话空闲时）。"""
    validate_session_id(session_id)
    key = session_key(workspace_uuid, session_id)
    turn_queue.resume(key)
    # 工作流运行结束后会话可能已从注册表移除（运行器已释放）：
    # 先确保 master runner 存在，后台泵才有执行者。
    try:
        await _get_or_create_runner(workspace_uuid, session_id)
    except Exception as exc:  # noqa: BLE001 —— 建 runner 失败时保持原样，让用户重试
        logger.warning("[queue] resume 时创建 runner 失败: %s", exc)
    _start_pump(key)
    return {"success": True}
