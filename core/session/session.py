"""Session management - independent of LLM client.

Directory structure:
  {workspace_dir}/.cili/sessions/
    {short_id}/               # 每个 session 一个目录（8 位十六进制）
      messages.jsonl          # 完整消息历史（追加式，UI 直接读取，保留压缩前会话）
      baseline.jsonl          # 统一基线快照流（完整 system/tools/user_blocks）
      index.json              # 模型提交视图：{schema_version, next_seq, commits[]}
      meta.json               # 会话属性（session_id/name/metadata）
      {tool_use_id}.txt       # Master Agent 工具输出（实时流式写入，供前端轮询）
      exec_{id}/              # 每个 Worker/Lite 子代理一个子目录
        index.json            # Worker/Lite 执行日志
        {tool_use_id}.txt     # Worker/Lite 工具输出

双读路径：
- UI 读 messages.jsonl 完整历史（append 序 = 会话序），从 index.json commits 合并 meta
- 模型读 index.json commits 视图（seq 引用 jsonl 内容 / summary 内嵌摘要 + 全部 meta），
  请求前缀取 baseline.jsonl 最后记录

压缩/无效化只改 commits（视图），jsonl 永不重写；revert/clear 是唯一显式截断 jsonl 的例外。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import secrets
import shutil
import threading
from pathlib import Path
from typing import Any

from core.fs_utils import (
    atomic_write_json,
    keyed_lock,
    load_json_or_backup,
)
from core.media.text_extract import real_user_text
from core.session import session_format
from core.teen.teen_mode import guard_or_raise
from core.time_utils import now_str

# exec_id 白名单：只允许字母、数字、下划线、短横线，防止路径穿越
_EXEC_ID_RE = re.compile(r'^[a-zA-Z0-9_-]+$')


def is_message_in_context(msg: dict) -> bool:
    """该消息是否进入 LLM 上下文（SessionStore 与 ConversationStore 共用的唯一谓词）。

    游标对齐（全压缩按 valid_messages 索引定位）依赖同一规则：两处一旦漂移，
    会误标 pinned 消息失效、或漏标本应压缩的旧消息。
    """
    meta = msg.get("meta", {})
    if meta.get("valid") is False:
        return False
    if meta.get("error_notice") or meta.get("file_card") or meta.get("delivery_notice"):
        return False
    if meta.get("compaction_event"):
        return False
    content = msg.get("content", "")
    if isinstance(content, list) and not content:
        return False
    return True

# 执行日志列表里任务描述/摘要的截断长度
_TASK_BRIEF_MAX = 100

# meta 中的内部字段（发送到 API 前剥离，包括消息级别和 block 级别）
# 内部元数据字段的唯一真源：序列化/送 LLM 前剥除，不发给 API。
# ConversationStore（runner 消息层）从此处导入，避免两处白名单各自演化而漏剥字段。
INTERNAL_META_FIELDS = frozenset({
    "valid", "output_path", "file_size", "truncated",
    "tool_name", "multimodal", "answered", "exec_id",
    # 遗留：meta.completed 已由启动迁移拆成 status / ask_user_completed，
    # 但迁移前落盘的会话仍可能带它，留在这里免得漏给模型
    "completed",
    "id", "seq", "summary", "error_notice", "background_notification",
    "compacted", "file_card", "model", "context_usage",
    "persist_history", "compaction", "compaction_event",
    "turn_id", "path", "attachment_id", "sha256", "width", "height",
    "reference_only", "image_refs", "image_index", "media_type",
    # 子代理执行状态（UI 用）：agent 工具结果的 meta 不应下发到模型
    "status", "phase", "stats", "background", "label", "epoch",
    "max_epochs", "continuation",
    # 工具结果展示用的结构化计数 / 耗时（前端读，不下发到模型）
    "duration_ms", "exit_code", "timed_out",
    "num_files", "total_files", "num_matches",
    "lines_shown", "total_lines", "lines", "bytes",
    "replacements", "num_results", "num_hits", "num_sessions", "pages",
    # 审批等待中：工具结果气泡由审批卡代替，前端据此隐藏
    "awaiting_approval",
    # 工作流运行表单占位/跳转链接（前端交互卡用，不下发模型）
    "workflow_inputs", "workflow_link",
    # 权限占位解析标记（批循环补发结果后即消费）
    "permission_resolved",
    # 工具结论（Conclude / Await）：派发层 → 循环的控制流信号。
    # 既不能下发模型（这里），也不能落盘（见 session_format.MEMORY_ONLY_META）。
    "conclusion",
    # 本回合思考耗时（UI 展示，不下发模型）
    "thinking_duration_ms",
})
# 兼容旧名（模块内引用）
_INTERNAL_META_FIELDS = INTERNAL_META_FIELDS



def _strip_internal_meta(meta: dict) -> dict | None:
    """剥离 meta 中的内部字段；无剩余字段时返回 None。"""
    stripped = {k: v for k, v in meta.items() if k not in _INTERNAL_META_FIELDS}
    return stripped or None


def build_exec_log_data(*, exec_id: str, session_id: str, task: str,
                        metadata: dict, summary: str, messages: list[dict]) -> dict:
    """构造 exec 日志（{exec_dir}/index.json）的统一 schema。

    ``SessionRunner`` 自主模式的进度/收尾共用此 schema，避免两处各自拼而漂移。
    ``messages`` 由调用方拆出写入 ``epochs/{n}.messages.jsonl``，index.json 只存
    其余元数据。
    """
    return {
        "exec_id": exec_id,
        "session_id": session_id,
        "task": task,
        "metadata": metadata,
        "summary": summary,
        "messages": messages,
    }


def preview_from_messages(messages: list[dict], *, fallback: str = "") -> str:
    """取最后一条真实 user 消息里的用户输入文本，前 200 字符作会话列表预览。

    跳过摘要、错误/后台/循环/上下文提示、附件、动态上下文与收尾消息；
    ``messages[0]`` 用 ``real_user_text()`` 过滤记忆/项目指令等注入 block。
    压缩后原首条 user 失效时回退到 ``fallback``（metadata.initial_preview）。
    """
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        meta = msg.get("meta") or {}
        if any(meta.get(key) for key in USER_TEXT_SKIP_META):
            continue
        text = real_user_text(msg)
        if text.strip():
            return text[:200]
    return (fallback or "")[:200]


# 非真实用户文本的合成标记；preview / 搜索 / 压缩指令共用一份。
USER_TEXT_SKIP_META = (
    "summary", "error_notice", "background_notification",
    "loop_warning", "context_warning", "budget",
    "attachment", "separate", "dynamic_context", "agent_wrapup",
    "mode_change", "approval_change", "todo_stale", "time_context",
)

# 权限/轮次判定额外排除的锚点类消息（pinned 任务、fork/handoff 交接）。
_USER_SYNTHETIC_META = USER_TEXT_SKIP_META + ("fork", "handoff", "pinned")


def first_real_user_text(messages: list[dict], *, limit: int = 200) -> str:
    """最早一条真实用户输入的文本（压缩回填 initial_preview 用）。"""
    for msg in messages:
        if not is_real_user_input(msg):
            continue
        text = real_user_text(msg).strip()
        if text:
            return text[:limit]
    return ""


def is_real_user_input(msg: dict, *, include_out_of_context: bool = False) -> bool:
    """该消息是否是用户真实发言（合成消息 / 附件 / 动态注入都不算）。

    纯 ``tool_result`` 的 user 消息是工具回路，不是用户发言：轮数统计、
    分支点等场景都不应把它当作一轮用户输入。

    ``include_out_of_context=True`` 时不再要求消息仍在上下文里：用于「本会话
    一共发生过几次用户发言」这类累计口径——压缩后老消息变 ``valid=False``，
    按默认口径计数会随压缩掉回去。
    """
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    if not include_out_of_context and not is_message_in_context(msg):
        return False
    content = msg.get("content")
    if isinstance(content, list):
        blocks = [block for block in content if isinstance(block, dict)]
        if blocks and all(block.get("type") == "tool_result" for block in blocks):
            return False
    meta = msg.get("meta") or {}
    return not any(meta.get(key) for key in _USER_SYNTHETIC_META)


def _clip_user_text(text: str, limit: int) -> str:
    """超长用户消息保留首尾，避免丢掉末尾的操作指令。"""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    marker = "\n…\n"
    if limit <= len(marker) + 2:
        return text[:limit]
    head = (limit - len(marker)) * 2 // 3
    tail = limit - len(marker) - head
    return text[:head] + marker + text[-tail:]


TURN_USER_INTENT_KEY = "turn_user_intent"


def set_turn_user_intent(session, turn_id: str, text: str) -> None:
    """回合开始时记录真实输入：全量压缩会把它从消息里摘掉，权限判定仍需可见。"""
    if session is None or not text:
        return
    session.metadata[TURN_USER_INTENT_KEY] = {
        "turn_id": str(turn_id or ""),
        "text": str(text)[:4000],
    }


def clear_turn_user_intent(session) -> None:
    if session is not None:
        session.metadata.pop(TURN_USER_INTENT_KEY, None)


def get_turn_user_intent(session, turn_id: str) -> list[str]:
    """只返回与当前回合 id 匹配的意图，避免旧回合授权被恢复回合误用。"""
    if session is None:
        return []
    data = session.metadata.get(TURN_USER_INTENT_KEY)
    if (isinstance(data, dict) and data.get("turn_id") == str(turn_id or "")
            and data.get("text")):
        return [str(data["text"])]
    return []


def recent_user_texts(messages: list[dict], *, limit: int = 3,
                      max_chars: int = 2000) -> list[str]:
    """最近 N 条真实用户输入文本；跳过合成消息与纯工具结果。

    供权限判定器判断“用户是否授权”。只取文本块，不取图片/附件/工具结果；
    每条最多 600 字符，总计不超过 max_chars。
    """
    items: list[str] = []
    total = 0
    for msg in reversed(messages or []):
        if len(items) >= limit or total >= max_chars:
            break
        if not is_real_user_input(msg):
            continue
        text = real_user_text(msg).strip()
        if not text:
            continue
        room = max_chars - total
        text = _clip_user_text(text, min(600, room))
        if not text:
            break
        items.append(text)
        total += len(text)
    return list(reversed(items))


logger = logging.getLogger(__name__)

# 新式会话文件布局
MESSAGES_FILE = session_format.MESSAGES_FILE
INDEX_FILE = session_format.INDEX_FILE
META_FILE = session_format.META_FILE
BASELINE_FILE = session_format.BASELINE_FILE
CHECKPOINTS_FILE = session_format.CHECKPOINTS_FILE
STATE_FILE = session_format.STATE_FILE
ATTACHMENTS_DIR = session_format.ATTACHMENTS_DIR
TOOL_RESULTS_DIR = session_format.TOOL_RESULTS_DIR
SCHEMA_VERSION = session_format.SCHEMA_VERSION


def session_key(workspace_uuid: str, session_id: str) -> str:
    """会话键的单一构造入口：``{workspace_uuid}:{session_id}``。"""
    return f"{workspace_uuid}:{session_id}"


def split_session_key(key: str) -> tuple[str, str]:
    """拆分会话键；无分隔符时返回 ``(key, "")``。"""
    workspace_uuid, _, session_id = key.partition(":")
    return workspace_uuid, session_id


def default_branch_name(
    parent_name: str,
    label: str | None,
    existing_names: list[str] | None = None,
) -> str:
    """生成 UI 安全的会话分支名，并对已有名称去重。"""
    base = (label or "").strip() or f"{(parent_name or '会话').strip()}·分支"
    base = re.sub(r"\s+", " ", base).strip()[:40] or "分支"
    existing = set(existing_names or [])
    if base not in existing:
        return base
    for i in range(2, 100):
        candidate = f"{base}-{i}"[:48]
        if candidate not in existing:
            return candidate
    return base


# 每个 session 目录一把写锁：串行化 jsonl 追加与 index.json/meta.json 原子重写
_SESSION_LOCKS: dict[Path, threading.Lock] = {}
_SESSION_LOCKS_GUARD = threading.Lock()


def _get_session_lock(session_dir: Path) -> threading.Lock:
    """获取（或创建）session 目录的写锁。"""
    return keyed_lock(_SESSION_LOCKS, _SESSION_LOCKS_GUARD, Path(session_dir))


def _drop_session_lock(session_dir: Path) -> None:
    """删除 session 时释放写锁，防止泄漏。"""
    session_dir = Path(session_dir)
    with _SESSION_LOCKS_GUARD:
        _SESSION_LOCKS.pop(session_dir, None)


def delete_session_dir(sessions_dir: Path, session_id: str) -> None:
    """会话目录的唯一物理删除入口（青少年模式守卫落点）。

    所有删除会话的调用方统一走这里：先过守卫（hard，解锁也不放行——
    要删除必须先关闭青少年模式），再 rmtree 并释放目录锁。调用方仍需
    自行从 runner 池摘除 runner（cleanup 会 save，顺序反了会把已删目录
    重建为空会话）。

    Raises:
        core.teen.teen_mode.TeenModeDenied: 青少年模式开启时
    """
    guard_or_raise("session_delete", hard=True, target=session_id)
    session_dir = Path(sessions_dir) / session_id
    if session_dir.exists():
        shutil.rmtree(session_dir)
    _drop_session_lock(session_dir)


# ========== jsonl 读写 ==========

def read_jsonl(path: Path | str, *, tolerant: bool = False) -> list[dict]:
    """读取 jsonl，逐行解析。

    默认遇到损坏行（断尾/崩溃残留）丢弃该行及之后内容——append 顺序下断尾
    之后不会再有完整数据；``tolerant=True`` 时只跳过坏行继续读（执行日志等
    各行独立，单行损坏不影响其它行）。
    """
    path = Path(path)
    if not path.exists():
        return []
    lines: list[dict] = []
    try:
        # 二进制逐行读取 + 逐行解码：非法字节只影响所在行（文本模式下解码
        # 错误会让整个文件读取中断）。utf-8-sig 兼容带 BOM 的手工编辑文件。
        with open(path, "rb") as f:
            for lineno, raw_line in enumerate(f, 1):
                try:
                    line = raw_line.decode("utf-8-sig").strip()
                except UnicodeDecodeError:
                    if tolerant:
                        logger.warning(f"[session] 跳过无法解码的行 {path}:{lineno}")
                        continue
                    logger.warning(
                        f"[session] 无法解码的行 {path}:{lineno}，丢弃该行及之后内容"
                    )
                    break
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    if isinstance(data, dict) and (
                        "role" in data or "content" in data or "_meta" in data
                    ):
                        session_format.normalize_legacy_message_meta(data)
                    lines.append(data)
                except json.JSONDecodeError:
                    if tolerant:
                        logger.warning(f"[session] 跳过损坏行 {path}:{lineno}")
                        continue
                    logger.warning(f"[session] 损坏行 {path}:{lineno}，丢弃该行及之后内容")
                    break
    except Exception as e:
        logger.warning(f"[session] 读取 jsonl 失败 {path}: {e}")
    return lines


def append_jsonl(path: Path | str, lines: list[dict]) -> None:
    """追加 jsonl 行（newline="" 保持 LF，fsync 后返回）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="") as f:
        for line in lines:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


write_jsonl = session_format.write_jsonl


# ========== 执行日志（worker/lite）消息 ==========

# 执行日志消息按 epoch 独立存放：{exec_dir}/epochs/{n}.messages.jsonl。
# index.json / epochs/{n}.json 只存元数据，消息不再塞进单个 JSON。
EXEC_EPOCHS_DIR = "epochs"


def exec_messages_path(exec_dir: Path | str, epoch: int) -> Path:
    """执行日志某个 epoch 的消息文件路径。"""
    return Path(exec_dir) / EXEC_EPOCHS_DIR / f"{int(epoch)}.messages.jsonl"


def append_exec_messages(path: Path | str, messages: list[dict], state: dict) -> None:
    """把执行日志消息增量写入 JSONL（尽量追加，必要时整文件重写）。

    ``state`` 是调用方持有的追加游标 ``{"count": int | None, "last": dict | None}``：
    消息通常只在尾部追加；压缩摘要会插入到中段，按「上一条已写消息」的对象
    身份检测失配后整文件重写，保证文件与内存一致。
    """
    path = Path(path)
    written = state.get("count")
    last = state.get("last")
    can_append = (
        isinstance(written, int)
        and 0 <= written <= len(messages)
        and (written == 0 or messages[written - 1] is last)
    )
    if can_append:
        if written < len(messages):
            append_jsonl(path, messages[written:])
    else:
        write_jsonl(path, messages)
    state["count"] = len(messages)
    state["last"] = messages[-1] if messages else None


# ========== 消息 <-> 行 / 提交 序列化 ==========
# 格式契约在 core.session.session_format（迁移与会话存储共用），这里保留私有别名。

_merge_block_meta = session_format.merge_block_meta
_jsonl_line = session_format.jsonl_line
message_from_line = session_format.message_from_line
_commit_for_message = session_format.commit_for_message
_summary_commit = session_format.summary_commit
_message_from_summary_commit = session_format.message_from_summary_commit


def _apply_model_content_rules(msg: dict) -> None:
    """模型视图重建：已回答的 tool_result 清空内联内容，交给
    _resolve_tool_results 从外部文件读取（否则 jsonl 原始内容会跳过文件读取）。"""
    content = msg.get("content")
    if not isinstance(content, list):
        return
    for block in content:
        if block.get("type") != "tool_result":
            continue
        bm = block.get("meta") or {}
        # 已回答的 ask_user 需 output_path 才读答案文件
        if bm.get("output_path") and bm.get("ask_user_completed"):
            block["content"] = None


# ========== 会话文件读取入口（web_api 复用） ==========

def read_view(session_dir: Path | str) -> dict:
    """读取 index.json 提交视图。"""
    return load_json_or_backup(Path(session_dir) / INDEX_FILE, {}) or {}


def _read_meta_raw(session_dir: Path | str) -> dict:
    """读取磁盘上的 meta.json 原始内容（不合并 state.json）。"""
    return load_json_or_backup(Path(session_dir) / META_FILE, {}) or {}


def read_meta(session_dir: Path | str) -> dict:
    """读取会话属性（兼容新旧格式的统一视图）。

    新格式把静态身份放 meta.json、当前态放 state.json；这里合并 state 为旧读者
    熟悉的 ``metadata`` / 顶层 ``preview`` / ``message_count`` 视图，不改磁盘。
    """
    session_dir = Path(session_dir)
    meta = _read_meta_raw(session_dir)
    if not isinstance(meta, dict):
        meta = {}
    if not session_format.is_new_format_dir(session_dir):
        return meta
    state_path = session_dir / session_format.STATE_FILE
    messages_path = session_dir / session_format.MESSAGES_FILE
    need_lines = not state_path.exists()
    if not need_lines and messages_path.exists():
        try:
            need_lines = (messages_path.stat().st_mtime_ns
                          > state_path.stat().st_mtime_ns)
        except OSError:
            need_lines = True
    lines: list[dict] | None = None
    last_line_id = ""
    if need_lines:
        lines = read_jsonl(messages_path) if messages_path.exists() else []
        for line in reversed(lines):
            if isinstance(line, dict) and line.get("id"):
                last_line_id = str(line["id"])
                break
        state, issues = session_format.read_state(
            session_dir,
            actual_message_count=len(lines),
            actual_last_message_id=last_line_id,
        )
    else:
        state, issues = session_format.read_state(session_dir)
        if any(code != "cache_stale" for code in issues):
            # state.json 损坏/版本不符：回退到 messages.jsonl 重算列表缓存字段
            lines = read_jsonl(messages_path) if messages_path.exists() else []
            for line in reversed(lines):
                if isinstance(line, dict) and line.get("id"):
                    last_line_id = str(line["id"])
                    break
    if lines is not None and (issues or not need_lines):
        raw_md = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else {}
        state["message_count"] = len(lines)
        state["last_message_id"] = last_line_id
        state_messages = [
            message_from_line(line, None, line.get("seq"))
            for line in lines if isinstance(line, dict)
        ]
        state["preview"] = preview_from_messages(
            state_messages, fallback=str(raw_md.get("initial_preview") or ""))
        last_created = ""
        for line in reversed(lines):
            if isinstance(line, dict) and line.get("created_at"):
                last_created = str(line["created_at"])
                break
        state["updated_at"] = last_created or str(state.get("updated_at") or "")
        state["agent_count"] = sum(
            1 for p in session_dir.glob("exec_*") if p.is_dir())
    merged = copy.deepcopy(meta)
    if not merged.get("session_id"):
        merged["session_id"] = state.get("session_id") or session_dir.name
    merged["metadata"] = session_format.merge_state_into_metadata(
        merged.get("metadata") if isinstance(merged.get("metadata"), dict) else {},
        state,
    )
    merged["preview"] = state.get("preview", "")
    merged["message_count"] = state.get("message_count", 0)
    return merged


def mark_session_meta(session_dir: Path | str, metadata: dict) -> bool:
    """给已存在的会话补写 metadata（只原子重写 meta.json，不动消息文件）。

    用于通道归属标记的旧会话收养（见 ``core/interfaces/common/state.py``）。
    有活跃 runner 时应改走 ``runner.session.metadata`` + ``save()``，否则
    runner 下一次 checkpoint 会用内存里的 metadata 覆盖本函数写入的标记。
    """
    session_dir = Path(session_dir)
    meta = _read_meta_raw(session_dir)
    if not meta:
        return False
    current = meta.get("metadata")
    if not isinstance(current, dict):
        current = {}
    current.update(metadata or {})
    if session_format.is_new_format_dir(session_dir):
        # 新格式 meta.json 只留静态键，避免把运行态写进 meta
        current = {
            k: v for k, v in current.items()
            if k in session_format.STATIC_META_KEYS
        }
    meta["metadata"] = current
    atomic_write_json(session_dir / META_FILE, meta)
    return True


def usage_total_for_session_dir(
    session_dir: Path | str,
    base: dict | None = None,
) -> dict:
    """会话级用量 = 主会话自身用量 + 所有子执行记录的用量。

    每个 runner 只在自己的 exec 日志 ``metadata.usage`` 里记自己的累计用量，
    会话总量在读取时把 ``{session_dir}/exec_*/meta.json`` 逐一相加即可，
    不存在双重记账。旧格式（run.json / epochs / 无 exec_id 的 index.json）
    不解析，用量按 0 计（设计 5.9.2）。

    ``base`` 为主会话自身用量；缺省读 meta.json 的 usage。
    """
    from core.usage import add_usage

    if isinstance(base, dict):
        total = copy.deepcopy(base)
    else:
        total = copy.deepcopy((read_meta(session_dir) or {}).get("usage") or {})
        if not isinstance(total, dict):
            total = {}
    root = Path(session_dir)
    for exec_dir in sorted(root.glob("exec_*")):
        meta = (read_meta(exec_dir) or {}).get("metadata")
        if not isinstance(meta, dict) or meta.get("exec_id") != exec_dir.name:
            continue  # 旧格式：不解析、不累加
        add_usage(total, meta.get("usage"))
    return total


# 新建会话时的占位名：此时展示名应改用首条消息预览（见 session_display_name）
PLACEHOLDER_SESSION_NAME = "新会话"
# 接口层建会话的默认名（CreateSessionRequest.name 的默认值）。与前端传的「新会话」
# 不一致是历史遗留，判定占位名时两者都要认，否则自动标题会误判为「用户已命名」。
PLACEHOLDER_SESSION_NAME_EN = "New Session"
UNNAMED_SESSION_NAME = "未命名"

# 标题来源（metadata.title_source）：等级递增，自动逻辑只能覆盖低等级。
# derived = 规则兜底（占位名/首条消息预览），auto = 模型生成，user = 用户手打。
TITLE_SOURCE_DERIVED = "derived"
TITLE_SOURCE_AUTO = "auto"
TITLE_SOURCE_USER = "user"
_TITLE_SOURCE_RANK = {
    TITLE_SOURCE_DERIVED: 0,
    TITLE_SOURCE_AUTO: 1,
    TITLE_SOURCE_USER: 2,
}


def is_placeholder_session_name(name: str) -> bool:
    """名字是否仍是建会话时的占位名（未被任何人命名过）。"""
    stripped = (name or "").strip()
    return stripped in (PLACEHOLDER_SESSION_NAME, PLACEHOLDER_SESSION_NAME_EN)


def title_source(metadata: dict | None) -> str:
    """会话标题来源；未标注的旧会话按 ``derived``（可被自动标题覆盖）。"""
    value = (metadata or {}).get("title_source")
    return value if value in _TITLE_SOURCE_RANK else TITLE_SOURCE_DERIVED


def can_auto_title(metadata: dict | None) -> bool:
    """自动标题是否有权覆盖当前标题：用户手打过名字就永久让位。"""
    return _TITLE_SOURCE_RANK[title_source(metadata)] < _TITLE_SOURCE_RANK[TITLE_SOURCE_USER]


def session_display_name(name: str, preview: str = "") -> str:
    """会话的**展示名**——Web 与 QQ 共用这一份，避免各写一套而漂移。

    规则：
    - 名字仍是占位名（新建会话时的「新会话」）且有首条消息预览 → 用**预览**
    - 否则 → 名字，再退到预览，最后退到「未命名」

    为什么占位名要换掉：列表里几条会话全叫「新会话」等于没有信息量；用户认得出的是
    自己说的第一句话。
    """
    name = (name or "").strip()
    preview = (preview or "").strip()
    if is_placeholder_session_name(name) and preview:
        return preview
    return name or preview or UNNAMED_SESSION_NAME


def _new_format_model_messages(
    session_dir: Path | str,
    *,
    lines: list[dict] | None = None,
    state: dict | None = None,
    checkpoint: dict | None = None,
    warnings: list[str] | None = None,
) -> list[dict]:
    """新格式模型视图：消息行 + 最新 checkpoint + state 失效 + 回复 JSON 叠加。"""
    session_dir = Path(session_dir)
    if lines is None:
        lines = read_jsonl(session_dir / MESSAGES_FILE)
    if state is None:
        state, _ = session_format.read_state(session_dir)
    if checkpoint is None:
        checkpoint = session_format.read_latest_checkpoint(session_dir)
    context = state.get("context") if isinstance(state.get("context"), dict) else {}
    invalidated = context.get("invalidated_ids") if isinstance(context, dict) else []
    messages = session_format.build_context_from_checkpoint(
        lines, checkpoint, invalidated_ids=invalidated, warnings=warnings,
    )
    for msg in messages:
        _apply_model_content_rules(msg)
    session_format.apply_reply_overlay(messages, session_dir)
    return messages


def build_model_messages(session_dir: Path | str, lines: list[dict] | None = None) -> list[dict]:
    """重建模型视图消息（新格式走 checkpoint/state；旧格式走 index.json commits）。"""
    session_dir = Path(session_dir)
    if session_format.is_new_format_dir(session_dir):
        return _new_format_model_messages(session_dir, lines=lines)

    view = read_view(session_dir)
    if lines is None:
        lines = read_jsonl(session_dir / MESSAGES_FILE)
    by_seq = {line.get("seq"): line for line in lines}
    messages = []
    for commit in view.get("commits", []):
        if "summary" in commit:
            messages.append(_message_from_summary_commit(commit))
            continue
        line = by_seq.get(commit.get("seq"))
        if line is None:
            continue  # 防御：jsonl 缺失/损坏的行跳过
        msg = message_from_line(line, commit.get("msg_meta"), commit.get("seq"))
        _merge_block_meta(msg.get("content"), commit.get("blocks"))
        _apply_model_content_rules(msg)
        messages.append(msg)
    session_format.apply_reply_overlay(messages, session_dir)
    return messages


def rebuild_view_from_jsonl(session_dir: Path | str) -> bool:
    """index.json 提交视图缺失/损坏时，从 messages.jsonl 重建。

    只恢复能从行派生的字段（seq/role/content/id/created_at 与压缩标记）；
    原本只存在于 commits 的块级 meta 会丢失。jsonl 不记录 ``valid`` 标记，
    被压缩失效的历史消息在重建后会回到有效状态（宁可多给上下文，不丢历史）。
    返回是否执行了重建。
    """
    session_dir = Path(session_dir)
    lines = read_jsonl(session_dir / MESSAGES_FILE)
    if not lines:
        return False
    commits: list[dict] = []
    next_seq = 0
    for line in lines:
        seq = line.get("seq")
        if not isinstance(seq, int) or seq < 0:
            continue
        next_seq = max(next_seq, seq + 1)
        msg = message_from_line(line, None, seq)
        meta = msg.get("meta") or {}
        if meta.get("compaction_event"):
            continue  # 仅 UI 可见的压缩事件行，不进模型提交视图
        if meta.get("summary"):
            commits.append(_summary_commit(msg))
        else:
            commits.append(_commit_for_message(msg, seq))
    atomic_write_json(session_dir / INDEX_FILE, {
        "schema_version": SCHEMA_VERSION,
        "next_seq": next_seq,
        "commits": commits,
    })
    logger.warning(
        "[session] index.json 提交视图缺失，已从 messages.jsonl 重建（%s 条）：%s",
        len(commits), session_dir,
    )
    return True


def ensure_new_format(session_dir: Path | str) -> bool:
    """保证旧会话目录处于旧 3 文件布局（新格式目录直接跳过）。

    - 已是新格式（state.json/checkpoints.jsonl）→ False；
    - 旧布局（index.json 含 commits）→ False；
    - messages.jsonl 存在但视图缺失/损坏 → 从 jsonl 重建；
    - 旧版单文件格式 → 迁移为新布局（旧 index.json 备份为 .legacy）。
    """
    session_dir = Path(session_dir)
    if session_format.is_new_format_dir(session_dir):
        return False
    index_file = session_dir / INDEX_FILE
    if index_file.exists():
        view = load_json_or_backup(index_file, {}) or {}
        if isinstance(view, dict) and "commits" in view:
            return False
    # 旧布局但提交视图丢失（index.json 损坏被备份或缺失）：从 jsonl 重建。
    # 不能走旧格式迁移——它会用 index.json 里不存在的 messages 覆盖 jsonl。
    if (session_dir / MESSAGES_FILE).exists():
        if rebuild_view_from_jsonl(session_dir):
            return True
    from core.migration import migrate_session_to_new_layout
    return migrate_session_to_new_layout(session_dir)


def is_ui_history_message(msg: dict) -> bool:
    """该消息是否进入聊天界面历史（磁盘视图与运行中内存视图共用同一规则）。

    压缩摘要 / 压缩事件由「关于会话」时间线展示；动态上下文（baseline / diff /
    收尾）是模型侧注入 —— 都不进聊天历史。
    """
    meta = msg.get("meta") or {}
    if meta.get("summary") or meta.get("compaction_event"):
        return False
    if meta.get("dynamic_context") or meta.get("agent_wrapup"):
        return False
    if meta.get("time_context"):
        return False
    return True


def load_history_messages(session_dir: Path | str) -> list[dict]:
    """聊天界面历史（不解析外部工具输出文件）。

    - 新格式：读 messages.jsonl 全部行（自描述，含块级 meta），按回复 JSON 叠加；
    - 旧格式：所有 jsonl 行 + 从 commits 合并 meta。
    过滤规则见 ``is_ui_history_message``（压缩摘要/事件与动态上下文不显示）。
    """
    session_dir = Path(session_dir)
    if session_format.is_new_format_dir(session_dir):
        raw_messages: list[dict] = []
        for line in read_jsonl(session_dir / MESSAGES_FILE):
            seq = line.get("seq")
            msg = message_from_line(line, None, seq)
            raw_messages.append(msg)
        session_format.apply_reply_overlay(raw_messages, session_dir)
        return [m for m in raw_messages if is_ui_history_message(m)]

    ensure_new_format(session_dir)
    view = read_view(session_dir)
    by_seq = {c.get("seq"): c for c in view.get("commits", []) if "seq" in c}
    messages = []
    for line in read_jsonl(session_dir / MESSAGES_FILE):
        seq = line.get("seq")
        commit = by_seq.get(seq)
        msg = message_from_line(line, commit.get("msg_meta") if commit else None, seq)
        if not is_ui_history_message(msg):
            continue
        if commit:
            _merge_block_meta(msg.get("content"), commit.get("blocks"))
        messages.append(msg)
    session_format.apply_reply_overlay(messages, session_dir)
    return messages


def load_history_meta(session_dir: Path | str) -> dict:
    """会话属性（UI/列表数据源），含迁移保障。"""
    session_dir = Path(session_dir)
    if not session_format.is_new_format_dir(session_dir):
        ensure_new_format(session_dir)
    meta = read_meta(session_dir)
    name = meta.get("name", "New Session")
    preview = meta.get("preview", "")
    metadata = meta.get("metadata", {})
    return {
        "session_id": meta.get("session_id") or session_dir.name,
        "name": name,
        "preview": preview,
        "message_count": meta.get("message_count", 0),
        "display_name": session_display_name(name, preview),
        "metadata": metadata if isinstance(metadata, dict) else {},
    }


generate_short_id = session_format.generate_short_id


class ExecLogStore:
    """Agent 执行日志存储：{session_dir}/exec_{id}/ 下的元数据与 epoch 消息读写。

    从 SessionStore 抽出的独立职责（避免 God Object），通过持有
    SessionStore 引用访问 session_dir/session_id。
    """

    def __init__(self, session: SessionStore):
        self._sm = session

    @property
    def session_dir(self) -> Path:
        return self._sm.session_dir

    def _generate_exec_id(self) -> str:
        """生成执行日志 ID：exec_{8位hex}。"""
        return f"exec_{secrets.token_hex(4)}"

    def load_agent_log(self, exec_id: str) -> dict | None:
        """加载单个 Agent 执行日志。

        Args:
            exec_id: 执行 ID（必须是白名单格式，否则拒绝，防路径穿越）

        Returns:
            执行日志数据，None 表示不存在
        """
        if not _EXEC_ID_RE.match(exec_id):
            raise ValueError(f"Invalid exec_id: {exec_id!r}")
        # 新格式：exec 目录是一套会话，状态在 meta.json
        exec_dir = self.session_dir / exec_id
        if (exec_dir / META_FILE).exists():
            md = (read_meta(exec_dir) or {}).get("metadata") or {}
            if isinstance(md, dict) and md.get("exec_id") == exec_id:
                return {
                    "exec_id": exec_id,
                    "task": md.get("task") or "",
                    "summary": md.get("summary") or "",
                    "metadata": md,
                    "messages": [],
                }
        if not exec_dir.is_dir():
            return None
        # 旧格式（run.json / epochs / 无 exec_id）不解析，按已作废返回
        return {
            "exec_id": exec_id,
            "task": "",
            "summary": "",
            "metadata": {"status": "deprecated"},
            "messages": [],
        }

    def load_execution(self, exec_id: str) -> dict | None:
        """加载执行日志（新格式三件套：messages.jsonl + commits + meta.json）。

        旧格式（run.json / epochs / 无 exec_id 的 index.json）不迁移、不解析，
        返回 status="deprecated"（已作废），消息与统计为空。
        """
        if not _EXEC_ID_RE.match(exec_id):
            raise ValueError(f"Invalid exec_id: {exec_id!r}")
        # 新格式：与主会话同构的三件套
        exec_dir = self.session_dir / exec_id
        if (exec_dir / META_FILE).exists():
            md = (read_meta(exec_dir) or {}).get("metadata") or {}
            if isinstance(md, dict) and md.get("exec_id") == exec_id:
                return {
                    "exec_id": exec_id,
                    "task": md.get("task") or "",
                    "summary": md.get("summary") or "",
                    "status": md.get("status") or "",
                    "stats": md.get("stats") or {},
                    "epochs": [],
                    "messages": load_history_messages(exec_dir),
                }
        if not exec_dir.is_dir():
            return None
        return {
            "exec_id": exec_id,
            "task": "",
            "summary": "",
            "status": "deprecated",
            "stats": {},
            "epochs": [],
            "messages": [],
        }

    def list_agent_logs(self) -> list[dict]:
        """列出所有 Agent 执行日志（仅元数据，不含消息）。

        Returns:
            元数据列表：[{exec_id, task, status, iterations, ...}, ...]
        """
        logs = []
        for exec_dir in self.session_dir.glob("exec_*"):
            if not exec_dir.is_dir():
                continue
            md = (read_meta(exec_dir) or {}).get("metadata") or {}
            if isinstance(md, dict) and md.get("exec_id") == exec_dir.name:
                logs.append({
                    "exec_id": exec_dir.name,
                    "task": (md.get("task") or "")[:_TASK_BRIEF_MAX],
                    "summary": md.get("summary", ""),
                    "metadata": md,
                })
                continue
            # 旧格式不解析，列表里保留一条「已作废」记录
            logs.append({
                "exec_id": exec_dir.name,
                "task": "",
                "summary": "",
                "metadata": {"status": "deprecated"},
            })
        # 按时间排序
        logs.sort(key=lambda x: x.get("metadata", {}).get("started_at", ""), reverse=False)
        return logs

    def delete_agent_log(self, exec_id: str) -> bool:
        """删除单个 Agent 执行目录（含 index.json 和工具输出文件）。

        Args:
            exec_id: 执行 ID（必须是白名单格式，否则拒绝，防路径穿越）

        Returns:
            True 表示成功删除
        """
        if not _EXEC_ID_RE.match(exec_id):
            raise ValueError(f"Invalid exec_id: {exec_id!r}")
        guard_or_raise("exec_log_delete", hard=True, target=exec_id)
        exec_dir = self.session_dir / exec_id
        if exec_dir.exists() and exec_dir.is_dir():
            shutil.rmtree(exec_dir)
            return True
        return False


class SessionIdentity:
    """最小会话身份：autonomous（worker/lite）下工具可见的全部会话信息。

    刻意只暴露标识与目录，不含 save()/update_usage() 等会话写操作——
    工具层不得直接改会话状态（用量由各自 runner 记账、读取时聚合）。
    """

    def __init__(self, session_id: str, session_dir: Path | None = None,
                 master_session_id: str = ""):
        self.session_id = session_id
        self.session_dir = session_dir
        # master 的 session id：LLM 后端会话头按它聚合同一会话的全部请求（含子
        # 代理），创建子 runner 时逐级透传。缺省回落到自身标识。
        self.master_session_id = master_session_id or session_id


class SessionStore:
    """独立管理会话数据，与 LLMClient 解耦。

    负责：
    - 消息管理（add, get, clear）
    - 持久化（load, save, delete）
    - 有效消息过滤（get_valid_messages）
    - 视图/提交（index.json commits）

    压缩在 ``core.compression`` + ``session_runner_runtime``；运行时用量由
    ``ConversationStore.update_usage`` 记账。``update_usage`` 仅保留给测试与
    历史数据（生产路径不调用）。Agent 执行日志由 ExecLogStore 承担（self.agent_logs）。

    Session 格式使用 Anthropic 格式，内部字段统一放入 meta: {}。
    """

    def __init__(self, session_id: str, sessions_dir: Path):
        # Allow empty string (means "not yet assigned") but validate non-empty IDs
        if session_id and not re.match(r'^[a-zA-Z0-9_-]+$', session_id):
            raise ValueError(f"Invalid session_id format: {session_id!r}")
        self.session_id = session_id
        # sessions_dir 是工作区级别的 sessions 目录
        self.sessions_dir = Path(sessions_dir)
        # session_dir 是当前 session 的目录
        self.session_dir = self.sessions_dir / session_id

        self.messages: list[dict] = []
        self._valid_messages_cache: list[dict] | None = None
        self._messages_dirty: bool = True
        # 单调版本号：任何变更（含原地改消息）递增 _index_version；
        # _persist 开头捕获、结尾写回，避免并发下 boolean 脏标记被覆盖丢变更
        self._index_version: int = 0
        self._persisted_version: int = 0
        # 版本号递增锁：并发 append/revert 下 `+=` 非原子（审查 P1-2）
        self._counter_lock = threading.Lock()
        # 磁盘 jsonl 已知最大 seq（load 时扫描一次；崩溃自愈防新消息序号碰撞）
        self._jsonl_max_seq: int = -1
        # 新格式：磁盘消息行数/最后一行 id（state.json 列表缓存）
        self._jsonl_line_count: int = 0
        self._last_message_id: str = ""
        # 新格式当前上下文态（state.json.context）与待写 checkpoint
        self._context_state: dict = {
            "epoch": 0,
            "usage": None,
            "invalidated_ids": [],
            "pruned_images": {"demoted_until": None},
        }
        self._pending_checkpoints: list[dict] = []
        self._checkpoint_generation: int = 0
        # 新格式：messages.jsonl 原始文件序的图片载体 id 缓存（水位定位用）
        self._carrier_ids: list[str] = []
        # 首个可能缺少 seq 的消息下标：稳态 flush 只从这里往后扫描，
        # 避免长会话每个工具批都 O(n) 全量遍历。
        self._pending_seq_start: int = 0
        # 新格式判定：state/checkpoints 存在 → 新；否则有旧 index/messages → 旧；
        # 全新目录（尚未落盘）按新格式创建。
        if session_format.is_new_format_dir(self.session_dir):
            self._new_format = True
        elif (self.session_dir / INDEX_FILE).exists() or (self.session_dir / MESSAGES_FILE).exists():
            self._new_format = False
        else:
            self._new_format = True
        now = now_str()
        self.metadata: dict = {
            "created_at": now,
            "updated_at": now,
            "usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "api_calls": 0,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 0,
            },
            "agent_count": 0,
            "context_usage_epoch": 0,
        }
        self.name: str = "New Session"
        # 由 SessionRunner 按 config.images.history_mode 设置；默认 current_turn。
        self.image_history_mode: str = "current_turn"

        # 确保目录存在
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.session_dir.mkdir(parents=True, exist_ok=True)

        # Agent 执行日志是独立职责，抽到 ExecLogStore
        self.agent_logs = ExecLogStore(self)

    # ========== 消息管理 ==========

    def add_message(self, role: str, content: Any, *, meta: dict | None = None,
                    flush: bool = False) -> None:
        """添加消息到会话。

        Args:
            role: 消息角色
            content: 消息内容
            meta: 消息级别的 meta 字段（存进 message["meta"]）。
                与 BaseSessionRunner/ConversationStore 的 add_message 同名同义
            flush: True 时立即追加 jsonl（崩溃不丢），False 仅内存 + 置脏，
                由后续 save() checkpoint 统一落盘（web_api 批量场景用 False）
        """
        message = {"role": role, "content": content}
        anchor_pending = False

        if meta:
            copied_meta = dict(meta)
            anchor_pending = bool(copied_meta.pop("usage_anchor_pending", False))
            if copied_meta:
                message["meta"] = copied_meta

        # 注入消息 id 与创建时间（已有则保留，兼容重建/重放场景）
        msg_meta = message.get("meta") or {}
        if "id" not in msg_meta:
            msg_meta["id"] = generate_short_id()
        if "created_at" not in msg_meta:
            msg_meta["created_at"] = now_str()
        message["meta"] = msg_meta
        if anchor_pending and role == "assistant" and self._new_format:
            self.set_usage_anchor_message_id(str(msg_meta.get("id") or ""))

        # 首个真实用户输入固化为会话预览：full compact 失效首条 user 后仍可回退
        if (role == "user" and "initial_preview" not in self.metadata
                and is_real_user_input(message)):
            text = real_user_text(message, join_all=True).strip()
            if text:
                self.metadata["initial_preview"] = text[:200]

        self.messages.append(message)
        self._messages_dirty = True
        self._bump_index_version()
        self.metadata["updated_at"] = now_str()
        if flush:
            lock = _get_session_lock(self.session_dir)
            with lock:
                self._append_pending_messages()
                self._write_meta_unlocked()

    def insert_message(self, index: int, role: str, content: Any, *,
                       meta: dict | None = None, flush: bool = False) -> None:
        """在消息列表中段插入一条消息（压缩摘要插到当前轮之前）。

        jsonl 仍按 seq 追加；模型视图顺序由 messages/commits 的逻辑顺序决定。
        插入点之前的消息已有序号，新消息在下次 checkpoint 时分配新 seq。
        """
        index = max(0, min(int(index), len(self.messages)))
        message = {"role": role, "content": content}
        if meta:
            message["meta"] = dict(meta)
        msg_meta = message.get("meta") or {}
        msg_meta.setdefault("id", generate_short_id())
        msg_meta.setdefault("created_at", now_str())
        message["meta"] = msg_meta

        self.messages.insert(index, message)
        self._messages_dirty = True
        self._bump_index_version()
        self.metadata["updated_at"] = now_str()
        # 新消息无 seq，且位于已有序号的消息之间：从插入点开始扫描分配
        self._pending_seq_start = min(self._pending_seq_start, index)
        if flush:
            lock = _get_session_lock(self.session_dir)
            with lock:
                self._append_pending_messages()
                self._write_meta_unlocked()

    def backup_history(self, keep: int = 3) -> Path | None:
        """full compact 前复制 messages.jsonl 到 ``compacted/``（只增不删，保留最近 keep 份）。"""
        src = self.session_dir / MESSAGES_FILE
        if not src.exists():
            return None
        backup_dir = self.session_dir / "compacted"
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = now_str().replace(" ", "-").replace(":", "").replace("-", "", 2)
        stamp = f"{stamp}-{secrets.token_hex(2)}"
        dest = backup_dir / f"{stamp}.messages.jsonl"
        try:
            shutil.copy2(src, dest)
        except OSError as e:
            logger.warning(f"[session] 压缩前备份历史失败: {e}")
            return None
        backups = sorted(backup_dir.glob("*.messages.jsonl"), key=lambda p: p.name)
        for old in backups[:-keep] if keep > 0 else backups:
            try:
                old.unlink()
            except OSError:
                pass
        return dest

    # ========== 统一基线文件（baseline.jsonl） ==========

    def append_baseline_record(self, record: dict) -> None:
        """追加一条完整基线快照到 baseline.jsonl（会话锁内 flush+fsync）。"""
        from core.session import baseline

        lock = _get_session_lock(self.session_dir)
        with lock:
            baseline.append_record(self.session_dir / BASELINE_FILE, record)

    def last_baseline_record(self) -> dict | None:
        """读取 baseline.jsonl 最后一条有效记录（无文件/全部损坏返回 None）。"""
        from core.session import baseline

        return baseline.read_last_valid_record(self.session_dir / BASELINE_FILE)

    def _clear_baseline_unlocked(self) -> None:
        """删除 baseline.jsonl（调用方必须已持有会话锁）。"""
        path = self.session_dir / BASELINE_FILE
        try:
            if path.exists():
                path.unlink()
        except OSError as e:
            logger.warning(f"[session] 清除基线文件失败 {path}: {e}")

    def clear_baseline(self) -> None:
        """删除 baseline.jsonl（清空会话/重置基线用）。"""
        lock = _get_session_lock(self.session_dir)
        with lock:
            self._clear_baseline_unlocked()

    def copy_baseline_to(self, dst_session_dir: Path) -> bool:
        """复制 baseline.jsonl 到目标会话目录（fork snapshot；不存在/空文件则 no-op）。"""
        src = self.session_dir / BASELINE_FILE
        if not src.exists():
            return False
        try:
            if src.stat().st_size == 0:
                return False
        except OSError:
            return False
        dst = Path(dst_session_dir) / BASELINE_FILE
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(src, dst)
            return True
        except OSError as e:
            logger.warning(f"[session] 复制基线文件失败: {e}")
            return False

    def append_ui_event(self, content: str, event: dict[str, Any]) -> None:
        """追加一条仅 UI 可见的事件行（如 L1 图片压缩）。

        写入 messages.jsonl，但不进入模型提交视图；重载后由 line.meta 识别。
        """
        self.add_message(
            "system",
            content,
            meta={"compaction_event": dict(event)},
            flush=True,
        )

    # ========== 新格式当前态 / checkpoint 接口 ==========

    def get_context_state(self) -> dict:
        """当前 context 态副本（epoch / usage / invalidated_ids / pruned_images）。"""
        ctx = copy.deepcopy(self._context_state)
        if not self._new_format:
            # 旧格式没有 state.json：epoch 沿用 metadata 口径
            raw_epoch = self.metadata.get("context_usage_epoch")
            if raw_epoch is not None:
                try:
                    ctx["epoch"] = int(raw_epoch)
                except (TypeError, ValueError):
                    pass
        return ctx

    def set_context_epoch(self, epoch: int) -> None:
        self._context_state["epoch"] = max(0, int(epoch))
        if not self._new_format:
            self.metadata["context_usage_epoch"] = self._context_state["epoch"]
        self._bump_index_version()

    def get_server_usage(self) -> dict | None:
        usage = self._context_state.get("usage")
        return copy.deepcopy(usage) if isinstance(usage, dict) else None

    def set_server_usage(self, usage: dict | None) -> None:
        self._context_state["usage"] = copy.deepcopy(usage) if isinstance(usage, dict) else None
        self._bump_index_version()

    def set_usage_anchor_message_id(self, message_id: str) -> None:
        """记录 usage 锚点对应的 assistant 消息 id（增量估算从该消息之后开始）。"""
        usage = self._context_state.get("usage")
        if not isinstance(usage, dict) or not message_id:
            return
        if usage.get("anchor_message_id") != message_id:
            usage["anchor_message_id"] = message_id
            self._bump_index_version()

    def get_invalidated_ids(self) -> list[str]:
        return list(self._context_state.get("invalidated_ids") or [])

    def add_invalidated_ids(self, ids: list[str]) -> list[str]:
        current = self._context_state.setdefault("invalidated_ids", [])
        seen = set(current)
        added = []
        for mid in ids or []:
            if isinstance(mid, str) and mid and mid not in seen:
                seen.add(mid)
                current.append(mid)
                added.append(mid)
        if added:
            self._bump_index_version()
        return added

    def clear_invalidated_ids(self) -> None:
        if self._context_state.get("invalidated_ids"):
            self._context_state["invalidated_ids"] = []
            self._bump_index_version()

    def get_demoted_until(self) -> str | None:
        pruned = self._context_state.get("pruned_images")
        if isinstance(pruned, dict):
            value = pruned.get("demoted_until")
            if isinstance(value, str) and value:
                return value
        return None

    def set_demoted_until(self, carrier_id: str | None) -> None:
        value = carrier_id if isinstance(carrier_id, str) and carrier_id else None
        pruned = self._context_state.setdefault("pruned_images", {})
        if pruned.get("demoted_until") != value:
            pruned["demoted_until"] = value
            self._bump_index_version()

    def add_checkpoint(
        self,
        *,
        reason: str,
        summary_id: str | None = None,
        kept_ids: list[str] | None = None,
        anchor_id: str | None = None,
        compaction: dict | None = None,
        flush: bool = False,
        reset_invalidated: bool = True,
    ) -> dict:
        """登记一条待写 checkpoint（下次持久化在消息行之后追加）。"""
        if reason not in ("compaction", "revert", "clear"):
            raise ValueError(f"invalid checkpoint reason: {reason!r}")
        self._checkpoint_generation += 1
        record: dict[str, Any] = {
            "type": "checkpoint",
            "version": session_format.CHECKPOINT_VERSION,
            "id": f"ck_{secrets.token_hex(4)}",
            "generation": self._checkpoint_generation,
            "timestamp": now_str(),
            "reason": reason,
            "summary_id": summary_id,
            "kept_ids": list(kept_ids or []),
        }
        if summary_id is None:
            record["anchor_id"] = anchor_id
        if isinstance(compaction, dict):
            record["compaction"] = copy.deepcopy(compaction)
        self._valid_messages_dirty()
        self._pending_checkpoints.append(record)
        if reset_invalidated:
            self._context_state["invalidated_ids"] = []
        self._bump_index_version()
        if flush and self._new_format:
            lock = _get_session_lock(self.session_dir)
            with lock:
                self._ensure_new_files_unlocked()
                self._persist_new()
        return record

    def _valid_messages_dirty(self) -> None:
        self._messages_dirty = True

    def _ensure_new_files_unlocked(self) -> None:
        """新格式基础文件存在（调用方必须持有会话锁）。"""
        self.session_dir.mkdir(parents=True, exist_ok=True)
        for name in (MESSAGES_FILE, session_format.CHECKPOINTS_FILE):
            path = self.session_dir / name
            if not path.exists():
                path.touch()

    def _new_state_payload(self) -> dict:
        """由内存 metadata/context + 列表缓存构造 state.json。"""
        preview = preview_from_messages(
            self.messages, fallback=self.metadata.get("initial_preview", ""))
        context = self.get_context_state()
        state = session_format.build_state_payload(
            self.session_id or self.session_dir.name,
            self.metadata,
            preview=preview,
            message_count=self._jsonl_line_count,
            last_message_id=self._last_message_id,
            context=context,
        )
        return state

    def _new_meta_payload(self) -> dict:
        """新格式 meta.json：静态身份/属性。"""
        return session_format.build_meta_payload(
            self.session_id or self.session_dir.name,
            self.name,
            self.metadata,
        )

    def _write_new_state_unlocked(self) -> None:
        if not self.session_dir.exists():
            return
        atomic_write_json(self.session_dir / STATE_FILE, self._new_state_payload())

    def _write_new_meta_unlocked(self) -> None:
        if not self.session_dir.exists():
            return
        atomic_write_json(self.session_dir / META_FILE, self._new_meta_payload())

    def _persist_new(self) -> None:
        """新格式持久化：messages 行 → checkpoints 行 → state.json → meta.json。"""
        persisted_version = self._index_version
        self._ensure_new_files_unlocked()
        self._append_pending_messages()
        pending_cps = list(self._pending_checkpoints)
        self._pending_checkpoints.clear()
        for record in pending_cps:
            session_format.append_checkpoint(self.session_dir, record)
        self._write_new_state_unlocked()
        self._write_new_meta_unlocked()
        self._persisted_version = persisted_version

    def _load_new(self) -> bool:
        """加载新格式会话目录。"""
        session_dir = self.session_dir
        if not session_format.is_session_dir(session_dir):
            return False
        if session_format.repair_jsonl_tail(session_dir / MESSAGES_FILE):
            logger.warning("[session] 已截断 messages.jsonl 坏尾: %s", session_dir)
        lines = read_jsonl(session_dir / MESSAGES_FILE)
        self._carrier_ids = self._image_carrier_ids_in_lines(lines)
        last_line_id = ""
        for line in reversed(lines):
            if isinstance(line, dict) and line.get("id"):
                last_line_id = str(line["id"])
                break
        state, issues = session_format.read_state(
            session_dir,
            session_id=self.session_id,
            actual_message_count=len(lines),
            actual_last_message_id=last_line_id,
        )
        for code in issues:
            logger.warning("[session] state.json 校验问题 %s: %s", session_dir, code)

        warnings: list[str] = []
        latest_ck = session_format.read_latest_checkpoint(session_dir)
        messages = _new_format_model_messages(
            session_dir, lines=lines, state=state,
            checkpoint=latest_ck, warnings=warnings,
        )
        for text in warnings:
            logger.warning("[session] %s", text)

        raw_meta = _read_meta_raw(session_dir)
        self.name = str(raw_meta.get("name") or "New Session")
        raw_md = raw_meta.get("metadata") if isinstance(raw_meta.get("metadata"), dict) else {}

        # 水位截断崩溃窗口：水位 id 不在文件中且 state.last_message_id 也已失效
        # （截断发生在 state 写盘之后）→ 按截断处理推进到文件中最后一个载体。
        # clear 后 last_message_id 为空（与文件一致），保留旧水位 id 不动。
        watermark_updated = False
        ctx = state["context"]
        demoted = (ctx.get("pruned_images") or {}).get("demoted_until")
        if demoted:
            carriers = self._image_carrier_ids_in_lines(lines)
            if demoted not in set(carriers):
                line_ids = {
                    str(line.get("id")) for line in lines
                    if isinstance(line, dict) and line.get("id")
                }
                # cache_stale 时 read_state 已把 state.last_message_id 重算为实际值，
                # 截断判断需要磁盘上的旧值
                old_last = str(state.get("last_message_id") or "")
                if "cache_stale" in issues:
                    try:
                        raw_state = json.loads(
                            (session_dir / STATE_FILE).read_text(encoding="utf-8"))
                        old_last = str((raw_state or {}).get("last_message_id") or "")
                    except Exception:  # noqa: BLE001 —— 读不到按未截断处理
                        pass
                if old_last and old_last not in line_ids:
                    new_demoted = carriers[-1] if carriers else None
                    ctx["pruned_images"]["demoted_until"] = new_demoted
                    watermark_updated = True
                    logger.warning(
                        "[session] 截断崩溃窗口：水位 %s 不在消息文件中，推进为 %s (%s)",
                        demoted, new_demoted, session_dir,
                    )

        cache_stale = "cache_stale" in issues
        if cache_stale:
            # 仅重算列表缓存，保留权威当前态
            state["message_count"] = len(lines)
            state["last_message_id"] = last_line_id
            state["preview"] = preview_from_messages(
                messages, fallback=str(raw_md.get("initial_preview") or ""))
            state["agent_count"] = int(
                raw_md.get("agent_count", raw_md.get("subagent_count", 0)) or 0)
            last_created = ""
            for line in reversed(lines):
                if isinstance(line, dict) and line.get("created_at"):
                    last_created = str(line["created_at"])
                    break
            state["updated_at"] = last_created or now_str()

        self.metadata = session_format.merge_state_into_metadata(raw_md, state)
        self._context_state = copy.deepcopy(state["context"])
        self._jsonl_max_seq = max(
            (line.get("seq", -1) for line in lines if isinstance(line, dict)),
            default=-1,
        )
        self._jsonl_line_count = len(lines)
        self._last_message_id = last_line_id
        self._pending_seq_start = len(messages)
        checkpoints = session_format.read_checkpoints(session_dir)
        self._checkpoint_generation = max(
            (int(ck.get("generation") or 0) for ck in checkpoints), default=0)
        self._pending_checkpoints = []
        self.messages = messages
        self._messages_dirty = True
        self._persisted_version = self._index_version
        if watermark_updated or any(code != "cache_stale" for code in issues) or cache_stale:
            self._bump_index_version()
        return True

    @staticmethod
    def _image_carrier_ids_in_lines(lines: list[dict]) -> list[str]:
        """按原始文件序提取含图载体 id（tool_result 的 tool_use_id 或旧顶层图块 id）。"""
        carriers: list[str] = []
        for line in lines:
            if not isinstance(line, dict):
                continue
            carriers.extend(session_format.image_carrier_ids(line.get("content")))
        return carriers

    def _carrier_order(self) -> list[str]:
        """原始文件序的图片载体 id：落盘行（缓存） + 尚未落盘的新消息（追加在尾部）。"""
        if not self._new_format:
            order: list[str] = []
            for msg in self.messages:
                if isinstance(msg, dict):
                    order.extend(session_format.image_carrier_ids(msg.get("content")))
            return order
        order = list(self._carrier_ids)
        seen = set(order)
        for msg in self.messages:
            if not isinstance(msg, dict):
                continue
            meta = msg.get("meta") or {}
            if meta.get("seq") is not None:
                continue
            for cid in session_format.image_carrier_ids(msg.get("content")):
                if cid not in seen:
                    seen.add(cid)
                    order.append(cid)
        return order

    def demoted_carriers(self) -> set[str]:
        """按 ``pruned_images.demoted_until`` 水位解析被降级的载体 id 前缀集合。

        水位 id 不在当前载体序列中（clear 后保留旧水位、或未落盘且已不存在）时
        视为无水位（返回空集），避免误伤新图。
        """
        until = self.get_demoted_until()
        if not until:
            return set()
        order = self._carrier_order()
        try:
            idx = order.index(until)
        except ValueError:
            return set()
        return set(order[:idx + 1])

    def _prune_orphan_sidecars_unlocked(self) -> None:
        """清理已落盘消息不再引用的 attachments/ 与 tool-results/ 文件。

        调用方必须持有会话锁；仅在 revert/clear 完成后调用。
        """
        rows = read_jsonl(self.session_dir / MESSAGES_FILE)
        commits = None
        if not self._new_format:
            view = load_json_or_backup(self.session_dir / INDEX_FILE, {}) or {}
            raw_commits = view.get("commits") if isinstance(view, dict) else None
            commits = raw_commits if isinstance(raw_commits, list) else []
        try:
            session_format.prune_orphan_sidecars(self.session_dir, rows, commits=commits)
        except Exception as exc:  # noqa: BLE001 —— 清理失败不影响已完成的截断
            logger.warning("[session] 清理孤儿 sidecar 失败 %s: %s", self.session_dir, exc)

    def _revert_new(self, msg_id: str) -> int:
        """新格式 revert：物理截断文件 + 必要时写 revert checkpoint + 水位推进。"""
        raw_lines = read_jsonl(self.session_dir / MESSAGES_FILE)
        target_idx = None
        for i, msg in enumerate(self.messages):
            if (msg.get("meta") or {}).get("id") == msg_id:
                target_idx = i
                break
        target_seq = None
        if target_idx is not None:
            deleted_count = len(self.messages) - target_idx
            target_seq = (self.messages[target_idx].get("meta") or {}).get("seq")
        else:
            # 压缩掉的历史消息不在当前模型视图里，但 UI 全历史仍可见 → 按原始行定位
            for line in raw_lines:
                if isinstance(line, dict) and str(line.get("id") or "") == msg_id:
                    seq = line.get("seq")
                    if isinstance(seq, int) and not isinstance(seq, bool):
                        target_seq = seq
                    break
            if target_seq is None:
                raise ValueError("未找到指定的消息")
            deleted_count = sum(
                1 for line in raw_lines
                if isinstance(line, dict) and isinstance(line.get("seq"), int)
                and not isinstance(line.get("seq"), bool)
                and line["seq"] >= target_seq
            )

        pre_carriers = self._image_carrier_ids_in_lines(raw_lines)
        if isinstance(target_seq, int) and not isinstance(target_seq, bool):
            keep_lines = [
                line for line in raw_lines
                if isinstance(line.get("seq"), int) and line["seq"] < target_seq
            ]
        else:
            # 未落盘的临时消息（无 seq）：仅从内存截断
            del self.messages[target_idx:]
            self._messages_dirty = True
            self._persist_new()
            self._carrier_ids = self._image_carrier_ids_in_lines(
                read_jsonl(self.session_dir / MESSAGES_FILE)
            )
            self._prune_orphan_sidecars_unlocked()
            return deleted_count

        write_jsonl(self.session_dir / MESSAGES_FILE, keep_lines)
        self._carrier_ids = self._image_carrier_ids_in_lines(keep_lines)
        self._jsonl_max_seq = max(
            (line.get("seq", -1) for line in keep_lines if isinstance(line, dict)),
            default=-1,
        )
        self._jsonl_line_count = len(keep_lines)
        keep_last_id = ""
        for line in reversed(keep_lines):
            if isinstance(line, dict) and line.get("id"):
                keep_last_id = str(line["id"])
                break
        self._last_message_id = keep_last_id

        latest_ck = session_format.read_latest_checkpoint(self.session_dir)
        need_revert_ckpt = False
        if latest_ck is not None:
            anchor = latest_ck.get("summary_id") or latest_ck.get("anchor_id")
            if anchor is not None and anchor not in {
                str(row.get("id")) for row in keep_lines if isinstance(row, dict)
            }:
                need_revert_ckpt = True
        if need_revert_ckpt:
            # 剩余有效消息（无摘要行、无 compaction_event、排除 invalidated）
            invalidated = set(self._context_state.get("invalidated_ids") or [])
            kept_ids = []
            for line in keep_lines:
                if not isinstance(line, dict):
                    continue
                lid = line.get("id")
                if not isinstance(lid, str) or not lid:
                    continue
                meta = line.get("meta") if isinstance(line.get("meta"), dict) else {}
                if meta.get("summary") or meta.get("compaction_event"):
                    continue
                if lid in invalidated:
                    continue
                kept_ids.append(lid)
            self.add_checkpoint(
                reason="revert",
                summary_id=None,
                kept_ids=kept_ids,
                anchor_id=keep_last_id or None,
            )

        # 水位推进：仅当旧水位载体原本在文件中、被本次截断移除时推进到剩余最后一个
        # 载体（无则 null）。旧水位已不在截断前文件里（如 clear 后保留的旧 id）保持不动，
        # 避免把 clear 后的新图误判为已降级。
        demoted = self.get_demoted_until()
        if demoted and demoted in set(pre_carriers):
            carriers = self._image_carrier_ids_in_lines(keep_lines)
            if demoted not in set(carriers):
                self.set_demoted_until(carriers[-1] if carriers else None)

        # 重建内存消息视图（按截断后文件 + 现有/新 checkpoint）；原地替换保留
        # SessionRunner/ConversationStore 共享的 list 引用（切片赋值，不重绑属性）
        self._context_state["invalidated_ids"] = [
            mid for mid in self._context_state.get("invalidated_ids", [])
            if mid in {str(row.get("id")) for row in keep_lines if isinstance(row, dict)}
        ] if not need_revert_ckpt else []
        rebuilt = _new_format_model_messages(
            self.session_dir,
            lines=keep_lines,
            state={"context": self._context_state},
            checkpoint=session_format.read_latest_checkpoint(self.session_dir),
        )
        self.messages[:] = rebuilt
        self._pending_seq_start = len(self.messages)
        self._messages_dirty = True
        self.metadata["updated_at"] = now_str()
        self._bump_index_version()
        self._persist_new()
        self._prune_orphan_sidecars_unlocked()
        return deleted_count

    def _bump_index_version(self) -> None:
        """线程安全递增 _index_version（并发 append/revert 下 `+=` 非原子，审查 P1-2）。"""
        with self._counter_lock:
            self._index_version += 1

    def get_valid_messages(self) -> list[dict]:
        """获取有效的消息（递归过滤 meta.valid=False 的消息和 blocks）。

        用于 API 请求前过滤。支持嵌套过滤：
        - 顶层 meta.valid=False 的消息会被移除
        - 剥离 meta 中的内部字段（不发送给 API）

        使用脏标记缓存：仅在消息变更时重建。
        """
        if not self._messages_dirty and self._valid_messages_cache is not None:
            # 浅拷贝只防调用方增删列表元素，内层 dict 仍与缓存共享 —— 调用方
            # 必须只读（当前调用点均只读；改内层会污染缓存）
            return list(self._valid_messages_cache)

        result = []
        for msg in self.messages:
            if not is_message_in_context(msg):
                continue
            meta = msg.get("meta", {})

            role = msg.get("role")
            content = msg.get("content", "")

            # 字符串内容直接保留
            if not isinstance(content, list):
                clean_msg = {"role": role, "content": content}
                # 剥离 meta 中的内部字段，保留其他 meta（如果存在）
                if meta:
                    stripped_meta = _strip_internal_meta(meta)
                    if stripped_meta:
                        clean_msg["meta"] = stripped_meta
                result.append(clean_msg)
                continue

            # 列表内容：保留所有 blocks，剥离 block 级别 meta 内部字段
            # 注意：新格式中 _valid 在 message 级别，不在 block 级别
            clean_blocks = []
            for block in content:
                clean_block = dict(block)
                # 剥离 block 级别的 meta 内部字段
                if "meta" in clean_block:
                    stripped_block_meta = _strip_internal_meta(clean_block["meta"])
                    if stripped_block_meta:
                        clean_block["meta"] = stripped_block_meta
                    else:
                        del clean_block["meta"]
                clean_blocks.append(clean_block)

            if clean_blocks:
                clean_msg = {"role": role, "content": clean_blocks}
                # 剥离 meta 中的内部字段，保留其他 meta（如果存在）
                if meta:
                    stripped_meta = _strip_internal_meta(meta)
                    if stripped_meta:
                        clean_msg["meta"] = stripped_meta
                result.append(clean_msg)

        self._valid_messages_cache = result
        self._messages_dirty = False
        return result

    def clear(self) -> None:
        """清空所有消息并落盘（显式销毁，唯一重写 jsonl 的例外之一）。

        agent.reset() 调用后不另存，故必须直接写盘。clear 前先取消并唤醒
        该会话的 live pending，再清掉 pending.json，避免旧等待线程复活。
        """
        try:
            from .pending_lifecycle import cancel_pending_for_store_path

            cancel_pending_for_store_path(self.session_dir)
        except Exception:  # noqa: BLE001 —— 待答清理失败不阻断 clear
            logger.debug("[session] 清理待答失败: %s", self.session_dir, exc_info=True)
        lock = _get_session_lock(self.session_dir)
        with lock:
            self.messages.clear()
            self.metadata.pop("initial_preview", None)
            # 派生自基线的展示口径随清空一并移除（保留 model_ref 等会话配置）
            self.metadata.pop("context_overhead", None)
            self.metadata.pop("last_server_usage", None)
            self._messages_dirty = True
            self.metadata["updated_at"] = now_str()
            jsonl_path = self.session_dir / MESSAGES_FILE
            if jsonl_path.exists():
                write_jsonl(jsonl_path, [])
            self._clear_baseline_unlocked()
            if self._new_format:
                self._ensure_new_files_unlocked()
                # clear checkpoint：summary null / kept [] / anchor null；epoch+1；水位保留
                self.add_checkpoint(
                    reason="clear", summary_id=None, kept_ids=[], anchor_id=None,
                )
                self._context_state["epoch"] = int(self._context_state.get("epoch") or 0) + 1
                self._context_state["invalidated_ids"] = []
                self._carrier_ids = []
                self._jsonl_max_seq = -1
                self._jsonl_line_count = 0
                self._last_message_id = ""
                self._pending_seq_start = 0
                self._persist_new()
                self._persisted_version = self._index_version
                self._prune_orphan_sidecars_unlocked()
                return
            atomic_write_json(self.session_dir / INDEX_FILE, {
                "schema_version": SCHEMA_VERSION,
                "next_seq": 0,
                "commits": [],
            })
            # 先重置 _jsonl_max_seq 再写 meta，否则 message_count 会残留旧值
            self._jsonl_max_seq = -1
            self._pending_seq_start = 0
            atomic_write_json(self.session_dir / META_FILE, self._meta_payload())
            self._persisted_version = self._index_version
            self._prune_orphan_sidecars_unlocked()

    def get_message_count(self) -> int:
        """获取消息数量。"""
        return len(self.messages)

    # ========== 持久化 ==========

    def mark_dirty(self) -> None:
        """标记 index.json/meta.json 已与内存不同步（供外部就地修改消息后调用）。"""
        self._bump_index_version()
        self._messages_dirty = True

    def flush(self) -> None:
        """追加新消息到 messages.jsonl 并 fsync，同时刷新摘要字段。

        新格式写 state.json 列表缓存；旧格式仍写 meta.json（不重写 index.json）。
        """
        lock = _get_session_lock(self.session_dir)
        with lock:
            if self._append_pending_messages():
                self._bump_index_version()
                self._write_meta_unlocked()

    def _write_meta_unlocked(self) -> None:
        """原子重写会话摘要（新格式写 state.json，旧格式写 meta.json）。"""
        if not self.session_dir.exists():
            return
        if self._new_format:
            self._ensure_new_files_unlocked()
            self._write_new_state_unlocked()
            return
        atomic_write_json(self.session_dir / META_FILE, self._meta_payload())

    def save(self, force: bool = False) -> None:
        """Checkpoint 持久化：追加新消息 + 原子重写 index.json/meta.json。

        无变更时短路（版本比对），避免高频调用下反复全量对账重写；
        force=True 强制重写（如初始建会话）。
        版本比对在锁外进行：即使并发下读到陈旧 persisted_version，最坏只是
        一次多余持久化（幂等 no-op），绝不会漏持久化并发写入的消息。
        """
        if not force and self._index_version == self._persisted_version:
            return
        lock = _get_session_lock(self.session_dir)
        with lock:
            self._persist()

    def _refresh_jsonl_max_seq(self, lines: list[dict] | None = None) -> None:
        """重新扫描 jsonl 的最大 seq（load/截断/清空后调用）。"""
        if lines is None:
            lines = read_jsonl(self.session_dir / MESSAGES_FILE)
        self._jsonl_max_seq = max((line.get("seq", -1) for line in lines), default=-1)
        self._pending_seq_start = 0

    def _append_pending_messages(self) -> bool:
        """为无 seq 的新消息分配 seq/id 并追加 jsonl。返回是否追加了行。

        幂等：已分配 seq 的消息跳过。调用方必须持有 _get_session_lock。
        """
        if self._new_format:
            next_seq = self._jsonl_max_seq + 1
            append_lines = []
            appended_ids: list[str] = []
            start = min(self._pending_seq_start, len(self.messages))
            pending = self.messages[start:]
            for msg in pending:
                if not isinstance(msg, dict):
                    continue
                meta = msg.get("meta") or {}
                if meta.get("summary") and not meta.get("persist_history"):
                    continue
                seq = meta.get("seq")
                if seq is None:
                    seq = next_seq
                    next_seq += 1
                    if "meta" not in msg:
                        msg["meta"] = {}
                    msg["meta"]["seq"] = seq
                    if "id" not in msg["meta"]:
                        msg["meta"]["id"] = generate_short_id()
                    line = session_format.format_message_line(msg, seq)
                    append_lines.append(line)
                    appended_ids.append(str(line.get("id") or ""))
            if append_lines:
                append_jsonl(self.session_dir / MESSAGES_FILE, append_lines)
                self._jsonl_max_seq = max(self._jsonl_max_seq, next_seq - 1)
                self._jsonl_line_count += len(append_lines)
                if appended_ids and appended_ids[-1]:
                    self._last_message_id = appended_ids[-1]
                self._carrier_ids.extend(self._image_carrier_ids_in_lines(append_lines))
            self._pending_seq_start = start + len(pending)
            return bool(append_lines)

        # 旧格式：崩溃自愈读 index next_seq；写旧式剥离块 meta 的 jsonl 行
        if self._jsonl_max_seq < 0:
            self._refresh_jsonl_max_seq()
            disk_next_seq = (load_json_or_backup(self.session_dir / INDEX_FILE, {}) or {}).get("next_seq", 0) or 0
        else:
            disk_next_seq = 0
        next_seq = max(disk_next_seq, self._jsonl_max_seq + 1)
        append_lines: list[dict] = []

        start = min(self._pending_seq_start, len(self.messages))
        pending = self.messages[start:]
        for msg in pending:
            if not isinstance(msg, dict):
                continue
            meta = msg.get("meta") or {}
            if meta.get("summary") and not meta.get("persist_history"):
                continue  # 旧会话的摘要仍只进提交视图；新压缩摘要随历史落盘
            seq = meta.get("seq")
            if seq is None:
                seq = next_seq
                next_seq += 1
                if "meta" not in msg:
                    msg["meta"] = {}
                msg["meta"]["seq"] = seq
                if "id" not in msg["meta"]:
                    msg["meta"]["id"] = generate_short_id()
                append_lines.append(_jsonl_line(msg, seq, getattr(self, "image_history_mode", "current_turn")))

        if append_lines:
            append_jsonl(self.session_dir / MESSAGES_FILE, append_lines)
            self._jsonl_max_seq = max(self._jsonl_max_seq, next_seq - 1)
        self._pending_seq_start = start + len(pending)
        return bool(append_lines)

    def _persist(self) -> None:
        """对账 self.messages → 磁盘文件（调用方必须持有 _get_session_lock）。

        新格式：messages.jsonl → checkpoints.jsonl → state.json → meta.json；
        旧格式：原有 index.json commits + meta.json 路径。
        """
        if not self.session_dir.exists():
            return
        if self._new_format:
            self._persist_new()
            return
        persisted_version = self._index_version
        self._append_pending_messages()
        self._rewrite_index_and_meta()
        self._persisted_version = persisted_version

    def _rewrite_index_and_meta(self) -> None:
        """派生 commits 并原子重写 index.json/meta.json。调用方必须持有 _get_session_lock。"""
        index_file = self.session_dir / INDEX_FILE
        disk_next_seq = (load_json_or_backup(index_file, {}) or {}).get("next_seq", 0) or 0
        next_seq = max(disk_next_seq, self._jsonl_max_seq + 1)
        max_seq = -1
        commits: list[dict] = []

        for msg in self.messages:
            if not isinstance(msg, dict):
                continue
            meta = msg.get("meta") or {}
            if meta.get("valid") is False:
                continue  # 已压缩失效（含旧摘要）：jsonl 保留，不进模型视图
            if meta.get("compaction_event"):
                continue  # 仅 UI 可见的压缩事件行，不进模型提交视图
            if meta.get("summary") and not meta.get("persist_history"):
                commits.append(_summary_commit(msg))
                continue  # 旧会话摘要只进提交视图（新摘要已随 jsonl 落盘）
            seq = meta.get("seq")
            if seq is None:
                # 未落 jsonl 的新消息（如并发 add_message 在 _append_pending_messages
                # walk 后加入）：seq 分配只归 _append_pending_messages（同时写 jsonl），
                # 这里若顺手分配会「只有 index 有 seq、jsonl 无行」，后续 persist 误以为
                # 已落盘而跳过 → 崩溃/重载丢消息（test_concurrent_save_no_loss_no_dup 复现）
                continue
            max_seq = max(max_seq, seq)
            commits.append(_commit_for_message(msg, seq))

        next_seq = max(next_seq, max_seq + 1)

        atomic_write_json(index_file, {
            "schema_version": SCHEMA_VERSION,
            "next_seq": next_seq,
            "commits": commits,
        })
        atomic_write_json(self.session_dir / META_FILE, self._meta_payload())

    def _jsonl_message_count(self) -> int:
        """jsonl 行数（seq 连续分配，恒等于 max_seq+1；空会话为 0）。"""
        return self._jsonl_max_seq + 1 if self._jsonl_max_seq >= 0 else 0

    def _meta_payload(self) -> dict:
        """meta.json 内容（preview/message_count 供列表纯 meta 读，免读 jsonl）。"""
        return {
            "session_id": self.session_id or self.session_dir.name,
            "name": self.name,
            "metadata": self.metadata,
            "preview": preview_from_messages(
                self.messages, fallback=self.metadata.get("initial_preview", "")),
            "message_count": self._jsonl_message_count(),
        }

    def load(self) -> bool:
        """从 session 目录加载会话（新格式 checkpoint/state；旧格式兼容读取）。"""
        session_dir = self.session_dir
        if self._new_format:
            return self._load_new()

        # 旧格式：先保证旧布局可用（index.json 缺失/损坏时重建）
        if (session_dir / INDEX_FILE).exists() or (session_dir / MESSAGES_FILE).exists():
            try:
                ensure_new_format(session_dir)
            except Exception as e:
                logger.error(f"Failed to migrate session {self.session_id}: {e}")
                return False

        if not (session_dir / INDEX_FILE).exists():
            return False

        lines = read_jsonl(session_dir / MESSAGES_FILE)
        self.messages = build_model_messages(session_dir, lines)
        self._refresh_jsonl_max_seq(lines)
        tail_recovered = self._append_uncommitted_tail(session_dir, lines)
        meta = read_meta(session_dir)
        self.name = meta.get("name", "New Session")
        # 类型校验：meta.json 里该键可能被写成 null/非 dict，直接赋值会让后续 .get 崩溃
        loaded_meta = meta.get("metadata")
        if isinstance(loaded_meta, dict):
            self.metadata = loaded_meta
        self._messages_dirty = True
        self._persisted_version = self._index_version
        if tail_recovered:
            # 恢复了未 checkpoint 的尾部：index 提交视图确实落后，下次 save 应收敛
            self._bump_index_version()
        return True

    def _append_uncommitted_tail(self, session_dir: Path, lines: list[dict] | None = None) -> bool:
        """崩溃自愈：把 jsonl 中已 flush 但未 checkpoint（seq 超出提交视图）的尾部
        消息追加回模型视图，避免 save 降频后进程崩溃丢失尾部消息。

        过滤依据 seq > 提交视图最大 seq：压缩已提交的 invalid 消息（jsonl 保留、
        commits 剔除）seq 不超界故不会复活；未提交的压缩/invalidate 变更则按
        jsonl 原始内容恢复（正确——压缩本身也未落盘）。
        """
        view = read_view(session_dir)
        max_committed = max(
            (c.get("seq", -1) for c in view.get("commits", []) if "seq" in c),
            default=-1,
        )
        if self._jsonl_max_seq <= max_committed:
            return False
        appended = False
        if lines is None:
            lines = read_jsonl(session_dir / MESSAGES_FILE)
        for line in lines:
            seq = line.get("seq", -1)
            if seq > max_committed:
                line_meta = line.get("meta")
                if isinstance(line_meta, dict) and line_meta.get("compaction_event"):
                    continue  # 仅 UI 事件，不进入模型视图
                msg = message_from_line(line, None, seq)
                _apply_model_content_rules(msg)
                self.messages.append(msg)
                appended = True
        return appended

    def delete(self) -> None:
        """删除会话目录（包括 index.json、exec 子目录和工具输出文件）。"""
        guard_or_raise("session_delete", hard=True, target=self.session_id)
        if self.session_dir.exists():
            shutil.rmtree(self.session_dir)
        _drop_session_lock(self.session_dir)

    def revert_to_message(self, msg_id: str) -> int:
        """撤销到指定消息：删除该消息及之后所有消息（截断 jsonl + commits）。

        Args:
            msg_id: 目标消息 meta.id

        Returns:
            删除的消息数

        Raises:
            ValueError: 未找到指定消息
        """
        guard_or_raise("message_revert", hard=True, target=msg_id)
        lock = _get_session_lock(self.session_dir)
        with lock:
            if self._new_format:
                return self._revert_new(msg_id)
            target_idx = None
            for i, msg in enumerate(self.messages):
                if msg.get("meta", {}).get("id") == msg_id:
                    target_idx = i
                    break
            if target_idx is None:
                raise ValueError("未找到指定的消息")
            deleted_count = len(self.messages) - target_idx

            target_seq = self.messages[target_idx].get("meta", {}).get("seq")
            if target_seq is None:
                # 摘要消息无 seq（jsonl 中不存在），仅从内存消息截断
                del self.messages[target_idx:]
                self._messages_dirty = True
                self._persist()
                self._prune_orphan_sidecars_unlocked()
                return deleted_count

            # 目标消息本身也删除（与旧 API 一致：撤销到该消息之前），
            # jsonl/commits/内存三者同步截断，避免幽灵消息
            self._truncate_jsonl_to(target_seq)
            self._refresh_jsonl_max_seq()
            del self.messages[target_idx:]
            self._messages_dirty = True
            # 中段插入的摘要可能持有大于目标 seq 的序号（逻辑位置在目标之前），
            # 其 jsonl 行已被截断；清掉序号，让 _persist 重新分配并补写。
            for msg in self.messages:
                meta = msg.get("meta") or {}
                seq = meta.get("seq")
                if isinstance(seq, int) and seq >= target_seq:
                    meta.pop("seq", None)
            self._pending_seq_start = 0
            # 预置 next_seq，让 _persist 复用被截断的序号
            atomic_write_json(self.session_dir / INDEX_FILE, {
                "schema_version": SCHEMA_VERSION,
                "next_seq": target_seq,
                "commits": [],
            })
            self._persist()
            self._prune_orphan_sidecars_unlocked()
            return deleted_count

    def _truncate_jsonl_to(self, min_seq: int) -> None:
        """物理截断 messages.jsonl，只保留 seq < min_seq 的行（显式销毁）。"""
        jsonl_path = self.session_dir / MESSAGES_FILE
        if not jsonl_path.exists():
            return
        keep = [line for line in read_jsonl(jsonl_path) if line.get("seq", -1) < min_seq]
        write_jsonl(jsonl_path, keep)

    @staticmethod
    def list_sessions(sessions_dir: Path) -> list[dict]:
        """列出所有会话，按更新时间倒序。

        返回会话元数据列表：[{session_id, name, updated_at, ...}, ...]
        """
        sessions_dir = Path(sessions_dir)
        if not sessions_dir.exists():
            return []

        sessions = []
        # 遍历子目录（每个 session 是一个目录；新格式无 index.json）
        for session_dir in sessions_dir.iterdir():
            if not session_dir.is_dir():
                continue
            if not session_format.is_session_dir(session_dir):
                continue
            try:
                if not session_format.is_new_format_dir(session_dir):
                    ensure_new_format(session_dir)
                meta = load_history_meta(session_dir)
                metadata = meta.get("metadata", {})

                sessions.append({
                    "session_id": meta.get("session_id", session_dir.name),
                    "name": meta.get("name", "Unnamed"),
                    "preview": meta.get("preview", ""),
                    "message_count": meta.get("message_count", 0),
                    **metadata,
                    # 派生值放最后，避免被 metadata 里的同名键覆盖
                    "display_name": meta.get("display_name")
                    or session_display_name(meta.get("name", ""), meta.get("preview", "")),
                })
            except Exception as e:
                logger.warning(f"Failed to load session {session_dir}: {e}")
                continue

        # 按更新时间倒序。updated_at 只精确到秒，同一秒建的两个会话会并列，
        # 并列时顺序取决于目录遍历次序 —— 对「列出序号 → 按序号切换」是致命的
        # （两次调用的序号可能指向不同会话）。用 session_id 兜底，保证确定性。
        sessions.sort(
            key=lambda x: (x.get("updated_at", ""), x.get("session_id", "")),
            reverse=True,
        )
        return sessions

    def rename(self, new_name: str) -> None:
        """重命名会话。"""
        self.name = new_name
        self.metadata["updated_at"] = now_str()
        self._bump_index_version()

    def set_hidden(self, hidden: bool) -> None:
        """设置会话隐藏状态。"""
        self.metadata["hidden"] = hidden
        self.metadata["updated_at"] = now_str()
        self._bump_index_version()

    def set_model_ref(self, ref: str | None) -> None:
        """设置会话级模型覆盖；ref 为空时清除（回退角色默认模型）。"""
        if ref:
            self.metadata["model_ref"] = ref
        else:
            self.metadata.pop("model_ref", None)
        self.metadata["updated_at"] = now_str()
        self._bump_index_version()

    # ========== 使用量追踪 ==========

    def update_usage(self, input_tokens: int = 0, output_tokens: int = 0,
                     api_calls: int = 0, cache_read_tokens: int = 0,
                     cache_creation_tokens: int = 0, model: str = "") -> None:
        """更新使用量统计（测试/历史数据用；生产路径由 ConversationStore 记账）。

        ``model`` 非空时同步记入 per-model 分桶（usage.models[model_name]），master/worker/lite
        的 token 用量分开归属；``total`` 保留旧的平铺字段供上下文面板与用量统计读取。
        """
        usage = self.metadata.get("usage", {})
        usage["input_tokens"] = usage.get("input_tokens", 0) + input_tokens
        usage["output_tokens"] = usage.get("output_tokens", 0) + output_tokens
        usage["api_calls"] = usage.get("api_calls", 0) + api_calls
        usage["cache_read_tokens"] = usage.get("cache_read_tokens", 0) + cache_read_tokens
        usage["cache_creation_tokens"] = usage.get("cache_creation_tokens", 0) + cache_creation_tokens

        if model:
            models = usage.setdefault("models", {})
            bucket = models.setdefault(model, {
                "input_tokens": 0, "output_tokens": 0, "api_calls": 0,
                "cache_read_tokens": 0, "cache_creation_tokens": 0,
            })
            bucket["input_tokens"] += input_tokens
            bucket["output_tokens"] += output_tokens
            bucket["api_calls"] += api_calls
            bucket["cache_read_tokens"] += cache_read_tokens
            bucket["cache_creation_tokens"] += cache_creation_tokens

        self.metadata["usage"] = usage
        self._bump_index_version()

    def get_usage(self) -> dict:
        """获取使用量统计（返回副本，防止调用方原地修改不触发保存）。"""
        raw_usage = self.metadata.get("usage")
        usage = copy.deepcopy(raw_usage) if isinstance(raw_usage, dict) else {}
        # 损坏/缺失的 state.json 回退默认 usage={}：补齐计数器，避免后续累加 KeyError
        for key in ("input_tokens", "output_tokens", "api_calls",
                    "cache_read_tokens", "cache_creation_tokens"):
            usage.setdefault(key, 0)

        # 旧版按首尾时间戳计速的字段已废弃（累计分子 / 进程窗口分母错配），读出时剥离
        usage.pop("first_token_time", None)
        usage.pop("last_token_time", None)

        usage.setdefault("prefill_speed", 0)
        usage.setdefault("generation_speed", 0)

        return usage

    def get_usage_total(self) -> dict:
        """会话总用量：主会话自身 + 所有子执行记录（读取时聚合，见模块函数）。"""
        return usage_total_for_session_dir(self.session_dir, base=self.get_usage())

    # ========== 工具方法 ==========

    @staticmethod
    def create_new_session(
        sessions_dir: Path, name: str = "New Session", *,
        metadata: dict | None = None,
        legacy_format: bool = False,
    ) -> SessionStore:
        """创建新会话（使用短 ID）。

        ``metadata`` 会在首次落盘前合并进 ``session.metadata``——通道归属
        标记（``core.channels.marker_metadata``）由此写入。
        ``legacy_format=True`` 时按旧 3 文件布局创建（旧会话 fork 保持旧格式）。
        """
        session_id = generate_short_id()
        session = SessionStore(session_id, sessions_dir)
        if legacy_format:
            session._new_format = False
        session.name = name
        from .session_owner import owner_metadata
        merged = owner_metadata(metadata)
        if metadata:
            merged.update(metadata)
        session.metadata.update(merged)
        # force：新会话无脏标记也需写出初始文件
        session.save(force=True)
        return session

    @staticmethod
    def load_session(session_id: str, sessions_dir: Path) -> SessionStore | None:
        """加载已存在的会话。

        返回 None 表示会话不存在（不创建目录：SessionStore.__init__ 会 mkdir，
        直接构造会把不存在的会话落成一个空壳目录）。
        """
        if not (Path(sessions_dir) / session_id).is_dir():
            return None
        session = SessionStore(session_id, sessions_dir)
        if session.load():
            return session
        return None

    def to_dict(self) -> dict:
        """转换为字典格式（用于 API 返回，返回深拷贝防止调用方污染内部状态）。"""
        return {
            "session_id": self.session_id,
            "name": self.name,
            "messages": copy.deepcopy(self.messages),
            "metadata": copy.deepcopy(self.metadata),
        }
