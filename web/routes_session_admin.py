"""会话管理路由域（列表 / 详情 / 导入导出 / 批量 / 执行日志）。"""

from __future__ import annotations

import asyncio
import codecs
import io
import json
import logging
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    Response,
)
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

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
from core.pending.store import PENDING_FILE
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
from core.session.session_format import (
    INDEX_FILE,
    STATE_FILE,
    STATIC_META_KEYS,
    build_meta_payload,
    is_new_format_dir,
    is_session_dir,
    normalize_legacy_message_meta,
    read_state,
    write_state_atomic,
)
from core.session.session_owner import (
    OWNER_KEYS,
    is_mine,
    owner_fields,
    owner_label,
    owner_metadata,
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
    _redact_secret_strings,
    _resolve_tool_results_for_session,
    _step_session_execution,
    _ui_history_from_runner,
    _workflow_secret_values,
    redact_workflow_secrets,
    session_path_resolver,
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
               "meta": line.get("meta") or {}}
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
        if not is_session_dir(session_dir):
            continue
        meta_file = session_dir / META_FILE
        index_file = session_dir / INDEX_FILE
        try:
            if meta_file.exists():
                # 新格式/旧 3 文件布局：read_meta 已合并 state.json 当前态
                meta = read_meta(session_dir)
                metadata = meta.get("metadata", {})
                mtime = meta_file.stat().st_mtime
                if is_new_format_dir(session_dir):
                    state_file = session_dir / STATE_FILE
                    if state_file.exists():
                        mtime = max(mtime, state_file.stat().st_mtime)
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
                    "_mtime": index_file.stat().st_mtime if index_file.exists() else meta_file.stat().st_mtime,
                })
        except Exception as e:
            logger.error(f"Failed to read session {session_dir}: {e}")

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
    if not is_session_dir(session_dir):
        raise HTTPException(status_code=404, detail="Session not found")

    try:
        # UI 读完整历史（含压缩前所有消息）。会话有 runner 时直接取内存状态：
        # 回合进行中 commits 只在 checkpoint 同步，磁盘视图会缺块级 meta
        # （工具名/耗时/外置输出路径），切会话或刷新就显示成「路径缺失」。
        meta = load_history_meta(session_dir)
        workspace_dir = ws_dir.parent
        runner = registry.get(session_key(workspace_uuid, session_id))
        messages = None
        if runner is not None:
            try:
                messages = await asyncio.to_thread(
                    _ui_history_from_runner, runner, workspace_dir=workspace_dir,
                )
            except Exception:  # noqa: BLE001 —— 快照撞上并发改写时退回磁盘视图
                logger.exception("[session] 运行中会话消息快照失败，回退磁盘历史")
                messages = None
        if messages is None:
            messages = load_history_messages(session_dir)
            # 磁盘历史可能早于图片引用化策略：内联 base64 原样下发会让长会话
            # 变成几十 MB 的 JSON + 每回合重建时重解码。只改视图，不动文件。
            messages = build_history_view(
                messages,
                path_resolver=session_path_resolver(session_dir, workspace_dir),
            )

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
_ZIP_ROOT_FILES = frozenset({
    "messages.jsonl", "checkpoints.jsonl", "state.json", "meta.json",
    "baseline.jsonl", "index.json", "approval_audit.jsonl", "goal.json",
})
_ZIP_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
_IMPORT_MAX_ENTRIES = 5000
_IMPORT_MAX_TOTAL_BYTES = 512 * 1024 * 1024


def _safe_zip_member_name(name: str) -> str | None:
    """校验 zip 成员相对路径：拒绝绝对路径/盘符/``..`` 与 Windows 非法字符。"""
    raw = str(name or "").replace("\\", "/")
    if not raw or raw.endswith("/"):
        return None
    parts = raw.split("/")
    for part in parts:
        if not part or part in (".", ".."):
            return None
        if part != part.strip() or part.endswith("."):
            return None
        if _ZIP_BAD_CHARS.search(part):
            return None
    return "/".join(parts)


def _validate_zip_entries(zf: zipfile.ZipFile) -> list[tuple[zipfile.ZipInfo, str]]:
    """导入前校验 zip 全部成员（白名单目录 + 体积/数量上限）。"""
    entries: list[tuple[zipfile.ZipInfo, str]] = []
    total = 0
    for info in zf.infolist():
        if info.is_dir():
            continue
        arc = _safe_zip_member_name(info.filename)
        if arc is None:
            raise HTTPException(status_code=400, detail="归档包含非法路径")
        parts = arc.split("/")
        top = parts[0]
        if len(parts) == 1:
            if top not in _ZIP_ROOT_FILES and not top.lower().endswith((".txt", ".json")):
                raise HTTPException(status_code=400, detail=f"归档包含未知文件：{arc}")
        elif top in ("attachments", "tool-results"):
            pass
        elif top.startswith("exec_") and _SAFE_ID_RE.fullmatch(top):
            pass
        else:
            raise HTTPException(status_code=400, detail=f"归档包含未知目录：{top}")
        total += max(0, int(info.file_size or 0))
        if len(entries) >= _IMPORT_MAX_ENTRIES or total > _IMPORT_MAX_TOTAL_BYTES:
            raise HTTPException(status_code=400, detail="归档过大")
        entries.append((info, arc))
    return entries


def _extract_zip_entries(
    zf: zipfile.ZipFile, dest: Path, entries: list[tuple[zipfile.ZipInfo, str]],
) -> None:
    total = 0
    for info, arc in entries:
        target = dest / arc
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with zf.open(info) as src, open(target, "wb") as dst:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _IMPORT_MAX_TOTAL_BYTES:
                        raise HTTPException(status_code=400, detail="归档过大")
                    dst.write(chunk)
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"解压会话归档失败：{e}")


def _decode_text_for_redaction(raw: bytes) -> str | None:
    """尽力解码待脱敏文本；无法确定编码返回 None（调用方跳过该文件）。"""
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        try:
            return raw.decode("utf-32")
        except UnicodeDecodeError:
            pass
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    if b"\x00" in raw and len(raw) % 2 == 0:
        for enc in ("utf-16-le", "utf-16-be"):
            try:
                text = raw.decode(enc)
            except UnicodeDecodeError:
                continue
            if "\x00" not in text:
                return text
    try:
        return raw.decode("gb18030")
    except UnicodeDecodeError:
        return None


def _redact_export_bytes(raw: bytes, arc: str, secrets: list[str]) -> bytes | None:
    """导出副本脱敏：文本/JSON/JSONL 中的工作流敏感值替换为 ***。

    文本后缀文件无法解码时返回 None（由调用方跳过，避免敏感值原样泄露）。
    """
    if not secrets:
        return raw
    suffix = Path(arc).suffix.lower()
    if suffix not in (".json", ".jsonl", ".txt", ".md", ".log"):
        return raw
    text = _decode_text_for_redaction(raw)
    if text is None:
        return None
    if suffix == ".jsonl":
        out_lines: list[str] = []
        for line in text.splitlines():
            if not line.strip():
                out_lines.append(line)
                continue
            try:
                rec = json.loads(line)
            except (TypeError, ValueError):
                out_lines.append(_redact_secret_strings(line, secrets))
                continue
            out_lines.append(
                json.dumps(_redact_secret_strings(rec, secrets), ensure_ascii=False)
            )
        return ("\n".join(out_lines) + ("\n" if out_lines else "")).encode("utf-8")
    if suffix == ".json":
        try:
            rec = json.loads(text)
        except (TypeError, ValueError):
            return _redact_secret_strings(text, secrets).encode("utf-8")
        return json.dumps(
            _redact_secret_strings(rec, secrets), ensure_ascii=False, indent=2
        ).encode("utf-8")
    return _redact_secret_strings(text, secrets).encode("utf-8")


def _build_session_zip(session_dir: Path, workspace_uuid: str, meta: dict) -> bytes:
    """打包会话目录为 zip：逻辑文件 + attachments/tool-results + 递归 exec_*。

    旧会话的 legacy cache 输出收拢进归档的 ``tool-results/``（附件进
    ``attachments/``）；源目录只读不改。文本内的敏感值按工作流绑定脱敏。
    """
    from core.ws.workspace_layout import legacy_tool_output_dir

    files: list[tuple[str, Path]] = []
    seen: set[str] = set()

    def _add(arc: str, path: Path) -> None:
        arc = arc.replace("\\", "/")
        if arc in seen or not path.is_file():
            return
        seen.add(arc)
        files.append((arc, path))

    def _add_legacy_cache(cache_key: str, prefix: str = "", alt_key: str = "") -> None:
        keys = [cache_key]
        if alt_key and alt_key not in keys:
            keys.append(alt_key)
        for key in keys:
            try:
                cache = legacy_tool_output_dir(workspace_uuid, key)
            except Exception:  # noqa: BLE001 —— 工作区目录不可用时跳过旧缓存
                continue
            if not cache.is_dir():
                continue
            for p in sorted(cache.rglob("*")):
                if not p.is_file():
                    continue
                rel = p.relative_to(cache).as_posix()
                if rel.startswith("attachments/"):
                    _add(f"{prefix}{rel}", p)
                elif p.suffix.lower() in (".txt", ".json"):
                    _add(f"{prefix}tool-results/{rel}", p)

    for f in sorted(session_dir.iterdir()):
        if not f.is_file() or f.name == PENDING_FILE:
            continue
        if f.name in _ZIP_ROOT_FILES or (
            f.suffix.lower() in (".txt", ".json") and not f.name.startswith(".")
        ):
            _add(f.name, f)
    for sub in ("attachments", "tool-results"):
        d = session_dir / sub
        if d.is_dir():
            for p in sorted(d.rglob("*")):
                if p.is_file():
                    _add(f"{sub}/{p.relative_to(d).as_posix()}", p)
    _add_legacy_cache(session_dir.name)
    for exec_dir in sorted(session_dir.glob("exec_*")):
        if not exec_dir.is_dir():
            continue
        prefix = f"{exec_dir.name}/"
        for f in sorted(exec_dir.iterdir()):
            if not f.is_file() or f.name == PENDING_FILE:
                continue
            if f.name in _ZIP_ROOT_FILES or (
                f.suffix.lower() in (".txt", ".json") and not f.name.startswith(".")
            ):
                _add(prefix + f.name, f)
        for sub in ("attachments", "tool-results"):
            d = exec_dir / sub
            if d.is_dir():
                for p in sorted(d.rglob("*")):
                    if p.is_file():
                        _add(f"{prefix}{sub}/{p.relative_to(d).as_posix()}", p)
        _add_legacy_cache(
            exec_dir.name, prefix, exec_dir.name.removeprefix("exec_"),
        )

    metadata = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
    workflow = metadata.get("workflow")
    workflow_id = str(workflow.get("workflow_id") or "") if isinstance(workflow, dict) else ""
    secrets = _workflow_secret_values(workspace_uuid, workflow_id) if workflow_id else []

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for arc, path in files:
            try:
                raw = path.read_bytes()
            except OSError as e:
                logger.warning("[session] 导出读取失败 %s: %s", path, e)
                continue
            redacted = _redact_export_bytes(raw, arc, secrets)
            if redacted is None:
                logger.warning("[session] 导出跳过无法解码的文本文件: %s", arc)
                continue
            zf.writestr(arc, redacted)
    return buf.getvalue()


def _read_json_dict(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _rewrite_legacy_image_ref_path(
    raw_path: str, *, final_dir: Path, workspace_dir: Path | None, default_exec: str = "",
) -> str:
    """旧格式 image_refs 路径 → 导入后会话目录附件的工作区相对路径。"""
    text = str(raw_path or "").replace("\\", "/")
    parts = [p for p in text.split("/") if p]
    if "attachments" not in parts:
        return raw_path
    att_idx = len(parts) - 1 - parts[::-1].index("attachments")
    tail = parts[att_idx + 1:]
    if not tail:
        return raw_path
    tail_rel = Path(*tail)
    explicit_exec = next((
        part for part in parts[:att_idx]
        if part.startswith("exec_")
        and (final_dir / part / "attachments" / tail_rel).exists()
    ), "")
    if explicit_exec:
        exec_part = explicit_exec
    elif default_exec and (final_dir / default_exec / "attachments" / tail_rel).exists():
        exec_part = default_exec
    elif (final_dir / "attachments" / tail_rel).exists():
        exec_part = ""
    else:
        exec_part = next((
            d.name for d in sorted(final_dir.glob("exec_*"))
            if d.is_dir() and (d / "attachments" / tail_rel).exists()
        ), "")
        if not exec_part:
            exec_part = next(
                (part for part in parts[:att_idx] if part.startswith("exec_")), ""
            ) or default_exec
    if exec_part:
        target = final_dir / exec_part / "attachments" / tail_rel
    else:
        target = final_dir / "attachments" / tail_rel
    if workspace_dir is not None:
        try:
            return target.relative_to(workspace_dir).as_posix()
        except ValueError:
            pass
    return target.as_posix()


def _rewrite_legacy_image_refs(
    obj: object, *, final_dir: Path, workspace_dir: Path | None,
    default_exec: str = "",
) -> bool:
    """递归重写旧格式回复/索引中的 image_refs[].path，返回是否发生改动。"""
    changed = False

    def walk(node: object) -> None:
        nonlocal changed
        if isinstance(node, dict):
            refs = node.get("image_refs")
            if isinstance(refs, list):
                for ref in refs:
                    if isinstance(ref, dict) and isinstance(ref.get("path"), str):
                        new_path = _rewrite_legacy_image_ref_path(
                            ref["path"], final_dir=final_dir,
                            workspace_dir=workspace_dir, default_exec=default_exec,
                        )
                        if new_path != ref["path"]:
                            ref["path"] = new_path
                            changed = True
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(obj)
    return changed


def _rebuild_import_identity(
    root: Path, new_id: str, upload_name: str = "",
    *, final_dir: Path | None = None, workspace_dir: Path | None = None,
) -> None:
    """导入归档身份重建：新 session_id、重置 owner/channel、重建 meta/state 校验。"""
    from core.channels import marker_metadata
    from core.time_utils import now_str

    meta_raw = _read_json_dict(root / "meta.json")
    index_raw = _read_json_dict(root / "index.json")
    old_session_id = str(meta_raw.get("session_id") or index_raw.get("session_id") or "")
    new_format = (root / STATE_FILE).exists() or (root / "checkpoints.jsonl").exists()
    name = str(meta_raw.get("name") or index_raw.get("name") or "").strip()[:100]
    if not name:
        stem = Path(upload_name).stem.strip()[:100] if upload_name else ""
        name = stem or "导入的会话"
    old_md = meta_raw.get("metadata")
    if not isinstance(old_md, dict):
        old_md = index_raw.get("metadata")
        if not isinstance(old_md, dict):
            old_md = {}
    if new_format:
        base_md = {k: v for k, v in old_md.items() if k in STATIC_META_KEYS}
    else:
        base_md = dict(old_md)
    for key in (*OWNER_KEYS, "channel", "channel_account", "channel_chat"):
        base_md.pop(key, None)
    marker = marker_metadata("web")
    base_md.update(marker)
    base_md.update(owner_metadata(marker))
    base_md["created_at"] = str(
        old_md.get("created_at") or base_md.get("created_at") or now_str()
    )
    base_md["updated_at"] = now_str()

    if new_format:
        atomic_write_json(root / "meta.json", build_meta_payload(new_id, name, base_md))
        state_path = root / STATE_FILE
        if state_path.exists():
            state_raw = _read_json_dict(state_path)
            if state_raw:
                state_raw["session_id"] = new_id
                state_raw["updated_at"] = base_md["updated_at"]
                try:
                    write_state_atomic(root, state_raw)
                except Exception:  # noqa: BLE001 —— 损坏 state 由加载校验回退默认
                    logger.warning("[session] 导入 state.json 重写失败: %s", root)
    else:
        meta_payload: dict = {
            "session_id": new_id,
            "name": name,
            "metadata": base_md,
        }
        for key in ("preview", "message_count"):
            if key in meta_raw:
                meta_payload[key] = meta_raw[key]
        atomic_write_json(root / "meta.json", meta_payload)
        final_root = final_dir if final_dir is not None else root
        if index_raw:
            refs_changed = _rewrite_legacy_image_refs(
                index_raw, final_dir=final_root, workspace_dir=workspace_dir,
            )
            if "messages" in index_raw and "commits" not in index_raw:
                index_raw["session_id"] = new_id
                index_raw["name"] = name
                index_raw["metadata"] = base_md
                atomic_write_json(root / "index.json", index_raw)
            elif "session_id" in index_raw or refs_changed:
                if "session_id" in index_raw:
                    index_raw["session_id"] = new_id
                atomic_write_json(root / "index.json", index_raw)
        for exec_dir in root.glob("exec_*"):
            if not exec_dir.is_dir():
                continue
            exec_index_path = exec_dir / "index.json"
            if not exec_index_path.is_file():
                continue
            exec_index = _read_json_dict(exec_index_path)
            if exec_index and _rewrite_legacy_image_refs(
                exec_index, final_dir=final_root, workspace_dir=workspace_dir,
                default_exec=exec_dir.name,
            ):
                atomic_write_json(exec_index_path, exec_index)

    if old_session_id and old_session_id != new_id:
        for exec_dir in root.glob("exec_*"):
            if not exec_dir.is_dir() or not (exec_dir / META_FILE).exists():
                continue
            e_meta = _read_json_dict(exec_dir / META_FILE)
            e_md = e_meta.get("metadata")
            if isinstance(e_md, dict) and e_md.get("parent_session_id") == old_session_id:
                e_md["parent_session_id"] = new_id
                atomic_write_json(exec_dir / META_FILE, e_meta)


def _import_zip_bytes(
    data: bytes, sessions_dir: Path, upload_name: str = "",
    *, workspace_dir: Path | None = None,
) -> SessionStore:
    """解压导入会话归档为新 session_dir；路径穿越/身份校验失败拒绝。"""
    from core.session.session_format import generate_short_id

    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail="不是有效的会话 zip 归档")
    with zf:
        entries = _validate_zip_entries(zf)
        names = {arc for _, arc in entries}
        if "messages.jsonl" not in names and "index.json" not in names:
            raise HTTPException(status_code=400, detail="归档缺少会话文件 messages.jsonl")
        new_id = generate_short_id()
        while (sessions_dir / new_id).exists():
            new_id = generate_short_id()
        sessions_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(tempfile.mkdtemp(
            prefix=f".import-{new_id}-", dir=str(sessions_dir.parent),
        ))
        if workspace_dir is None and sessions_dir.name == "sessions":
            workspace_dir = sessions_dir.parent.parent
        try:
            _extract_zip_entries(zf, tmp_dir, entries)
            # 导入忽略 pending.json（旧待答不可恢复，不参与导入后的运行态恢复）
            (tmp_dir / PENDING_FILE).unlink(missing_ok=True)
            for exec_dir in tmp_dir.glob("exec_*"):
                if exec_dir.is_dir():
                    (exec_dir / PENDING_FILE).unlink(missing_ok=True)
            _rebuild_import_identity(
                tmp_dir, new_id, upload_name,
                final_dir=sessions_dir / new_id, workspace_dir=workspace_dir,
            )
            shutil.move(str(tmp_dir), str(sessions_dir / new_id))
            tmp_dir = None
        finally:
            if tmp_dir is not None and tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
    session = SessionStore.load_session(new_id, sessions_dir)
    if session is None:
        shutil.rmtree(sessions_dir / new_id, ignore_errors=True)
        raise HTTPException(status_code=400, detail="会话归档无法加载")
    return session


def _import_legacy_json_payload(payload: dict, sessions_dir: Path) -> SessionStore:
    """旧 JSON 导出格式（cili-session v1）导入兼容。"""
    raw_messages = payload.get("messages") if isinstance(payload, dict) else None
    if not isinstance(raw_messages, list):
        raise HTTPException(status_code=400, detail="导入文件缺少 messages")
    if len(raw_messages) > 5000:
        raise HTTPException(status_code=400, detail="消息过多（最多 5000 条）")
    cleaned: list[tuple[str, object, dict | None]] = []
    for item in raw_messages:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="消息格式非法")
        normalize_legacy_message_meta(item)
        role = str(item.get("role") or "")
        content = item.get("content")
        # system 是安全边界的系统事件（环境 baseline / 循环警告等），导出会保留，
        # 导入时必须原样接受，否则带事件的会话导出后无法再导入。
        if role not in ("user", "assistant", "system") or not isinstance(content, (str, list)):
            raise HTTPException(status_code=400, detail="消息格式非法（role/content）")
        if isinstance(content, list):
            # 外部工具结果文件不随导入复制；内容已内联在 block 里
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("meta"), dict):
                    block["meta"].pop("output_path", None)
        meta = item.get("meta") if isinstance(item.get("meta"), dict) else None
        if meta is not None:
            # jsonl 序号属于原会话文件，导入后要重新分配，否则新消息不会落盘
            meta = {k: v for k, v in meta.items() if k != "seq"}
        cleaned.append((role, content, meta))
    name = str(payload.get("name") or "").strip()[:100] or "导入的会话"
    session = SessionStore.create_new_session(
        sessions_dir, name, metadata=marker_metadata("web"))
    for role, content, meta in cleaned:
        session.add_message(role, content, meta=meta)
    session.save(force=True)
    return session


@router.get("/api/workspaces/{workspace_uuid}/sessions/{session_id}/export")
async def export_session(workspace_uuid: str, session_id: str,
                         ws_dir: Path = Depends(require_workspace_data_dir)):
    """导出会话为 zip 归档（逻辑文件 + attachments/tool-results + 子代理目录）。"""
    validate_session_id(session_id)
    session_dir = sessions_dir_for_data_dir(ws_dir) / session_id
    require_session_dir(session_dir)
    runner = registry.get(session_key(workspace_uuid, session_id))
    if runner is not None:
        from core.pending.lookup import has_live_pending

        checker = getattr(runner, "is_running", None)
        running = bool(checker()) if callable(checker) else False
        if running or has_live_pending(runner):
            raise HTTPException(status_code=409, detail="会话正在运行或等待待答，暂时无法导出")
    try:
        meta = await asyncio.to_thread(load_history_meta, session_dir)
        zip_bytes = await asyncio.to_thread(
            _build_session_zip, session_dir, workspace_uuid, meta,
        )
    except Exception as e:
        logger.error(f"Failed to export session {session_id}: {e}")
        raise HTTPException(status_code=500, detail="导出会话失败")
    display_name = "".join(
        ch for ch in str(meta.get("name") or "会话") if ch not in '/\\:*?"<>|\r\n'
    ).strip() or "会话"
    filename = f"{display_name}.zip"
    headers = {
        "Content-Disposition": (
            f"attachment; filename=\"session.zip\"; "
            f"filename*=UTF-8''{quote(filename)}"
        ),
    }
    return Response(content=zip_bytes, media_type="application/zip", headers=headers)


@router.post("/api/workspaces/{workspace_uuid}/sessions/import")
async def import_session(
    workspace_uuid: str,
    request: Request,
    ws_dir: Path = Depends(require_workspace_data_dir),
):
    """导入会话：multipart zip 归档；旧 JSON（cili-session v1）请求体兼容。"""
    sessions_dir = sessions_dir_for_data_dir(ws_dir)
    content_type = (request.headers.get("content-type") or "").lower()
    try:
        if content_type.startswith("multipart/form-data"):
            try:
                form = await request.form()
            except StarletteHTTPException:
                raise
            except Exception as e:  # noqa: BLE001 —— form 解析器异常（缺 boundary 等）
                logger.warning("[session] 导入表单解析失败: %s", e)
                raise HTTPException(status_code=400, detail="不是有效的会话导入表单")
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                raise HTTPException(status_code=400, detail="导入文件缺失")
            data = await upload.read()
            upload_name = str(getattr(upload, "filename", "") or "")
            if data[:2] == b"PK":
                session = await asyncio.to_thread(
                    _import_zip_bytes, data, sessions_dir, upload_name,
                    workspace_dir=ws_dir.parent,
                )
            else:
                try:
                    payload = json.loads(data.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    raise HTTPException(status_code=400, detail="不是有效的会话文件")
                if not isinstance(payload, dict):
                    raise HTTPException(status_code=400, detail="导入文件缺少 messages")
                session = await asyncio.to_thread(
                    _import_legacy_json_payload, payload, sessions_dir,
                )
        else:
            try:
                payload = await request.json()
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=400, detail="不是有效的会话文件")
            if not isinstance(payload, dict):
                raise HTTPException(status_code=400, detail="导入文件缺少 messages")
            session = await asyncio.to_thread(
                _import_legacy_json_payload, payload, sessions_dir,
            )
    except HTTPException:
        raise
    except StarletteHTTPException as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail) from e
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

        meta = load_json_or_backup(session_dir / META_FILE, {}) or {}
        meta["name"] = request.name
        metadata = meta.setdefault("metadata", {})
        metadata["title_source"] = TITLE_SOURCE_USER
        if is_new_format_dir(session_dir):
            meta["metadata"] = {
                k: v for k, v in metadata.items() if k in STATIC_META_KEYS
            }
            atomic_write_json(session_dir / META_FILE, meta)
            state, _ = read_state(session_dir)
            state["updated_at"] = now
            write_state_atomic(session_dir, state)
        else:
            metadata["updated_at"] = now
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
    meta = load_json_or_backup(session_dir / META_FILE, {}) or {}
    metadata = meta.setdefault("metadata", {})
    metadata["hidden"] = hidden
    if is_new_format_dir(session_dir):
        meta["metadata"] = {k: v for k, v in metadata.items() if k in STATIC_META_KEYS}
        atomic_write_json(session_dir / META_FILE, meta)
        state, _ = read_state(session_dir)
        state["updated_at"] = now_str()
        write_state_atomic(session_dir, state)
    else:
        metadata["updated_at"] = now_str()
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
        if not is_session_dir(session_dir):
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
    payload["messages"] = await asyncio.to_thread(
        build_history_view, payload["messages"],
        path_resolver=session_path_resolver(exec_dir, ws_dir.parent),
    )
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

