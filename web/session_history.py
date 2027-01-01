"""会话历史视图构造与工具结果回填（helper，不挂路由）。"""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path

from core.compression import (
    truncate_middle,
    truncate_result,
)
from core.media.image_pipeline import ui_image_content
from core.session.session import (
    SessionStore,
    is_ui_history_message,
    load_history_messages,
)
from core.workflows.model import SECRET_MASK

logger = logging.getLogger(__name__)

_UI_TOOL_RESULT_MAX_CHARS = 20_000
_UI_TOOL_RESULT_TRUNCATED_TOKENS = 2_000


def _workflow_secret_values(workspace_uuid: str, workflow_id: str) -> list[str]:
    """当前工作流已保存的真实敏感输入值（供只读 UI 视图脱敏）。"""
    from core.workflows import store as workflow_store
    try:
        secrets_map = workflow_store.load_secrets(workspace_uuid, workflow_id)
    except Exception:
        secrets_map = {}
    out: list[str] = []
    for value in (secrets_map or {}).values():
        if isinstance(value, str) and value and value not in out:
            out.append(value)
    return out


def _redact_secret_strings(obj, secrets: list[str]):
    if isinstance(obj, str):
        for secret in secrets:
            if secret in obj:
                obj = obj.replace(secret, SECRET_MASK)
        return obj
    if isinstance(obj, list):
        return [_redact_secret_strings(item, secrets) for item in obj]
    if isinstance(obj, dict):
        return {key: _redact_secret_strings(value, secrets)
                for key, value in obj.items()}
    return obj


def redact_workflow_secrets(obj, workspace_uuid: str, metadata: dict | None):
    """按会话 metadata.workflow 绑定的工作流，把真实敏感值从 UI 视图抹成 ***。

    v3 起敏感输入值只注入脚本步骤的 stdin，不进入代理步骤/主会话；
    Web 历史 / 执行详情 / 工作流接口仍按 secrets.json 做纵深脱敏。
    """
    if not workspace_uuid or not isinstance(metadata, dict):
        return obj
    workflow = metadata.get("workflow")
    workflow_id = str(workflow.get("workflow_id") or "") if isinstance(workflow, dict) else ""
    if not workflow_id:
        return obj
    secrets = _workflow_secret_values(workspace_uuid, workflow_id)
    if not secrets:
        return obj
    return _redact_secret_strings(obj, secrets)


def _is_workflow_step_prompt(content) -> bool:
    """工作流步骤的 user 提示词（由 WorkflowRunner 生成）；兼容旧版前缀。

    ``content`` 可以是整条 user 消息（dict）：首条 user 里记忆/接口 baseline 等
    注入 block 在前面，要走 ``real_user_text`` 跳过它们再判断前缀。
    """
    from core.media.text_extract import message_text, real_user_text
    if isinstance(content, dict):
        text = real_user_text(content)
    else:
        text = message_text(content, strip=False)
    text = text.strip()
    return (text.startswith("# 工作流「") or text.startswith("# 工作流\"")
            or text.startswith("# 任务「") or text.startswith("# 任务\""))
def _step_session_execution(exec_id: str, sessions_dir: Path) -> dict | None:
    """回落：exec_id 即工作流步骤会话 id，取该会话中本步骤的轨迹。"""
    step_session = SessionStore.load_session(exec_id, sessions_dir)
    if step_session is None:
        return None
    meta = step_session.metadata or {}
    step_meta = meta.get("workflow") or meta.get("task")
    if not isinstance(step_meta, dict):
        return None
    messages = [
        m for m in step_session.get_valid_messages()
        if not (m.get("_meta") or {}).get("time_context")
    ]
    start = -1
    for index, message in enumerate(messages):
        if message.get("role") == "user" and _is_workflow_step_prompt(message):
            start = index
    if start < 0:
        return None
    return {
        "exec_id": exec_id,
        "task": "工作流步骤",
        "summary": "",
        "status": "completed",
        "stats": {},
        "epochs": [],
        "messages": messages[start:],
        "metadata": {
            "step_session_id": exec_id,
            "workflow_id": str(step_meta.get("workflow_id") or ""),
            "workflow_step": True,
            "session_id": exec_id,
            "status": "completed",
            "phase": "done",
            "stats": {},
        },
    }
def _multimodal_result_text(file_content: str) -> str | None:
    """多模态工具输出 .json → 前端可显示的纯文本（文本块拼接）。

    图片块不内联给前端（base64 太大），正文里的 ``[Image: path (mime)]``
    文本块已足够定位缩略图。返回 None 表示不是多模态格式。
    """
    try:
        data = json.loads(file_content)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("type") != "multimodal":
        return None
    parts = []
    image_count = 0
    for block in data.get("blocks") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
        elif block.get("type") == "image":
            image_count += 1
    text = "\n".join(p for p in parts if p.strip()).strip()
    if text:
        return text
    if image_count:
        return f"[{image_count} 张图片]"
    return None
def session_path_resolver(session_dir: Path | str, workspace_dir=None):
    """会话相对路径展开器：``source.path`` → 工作区相对路径（或绝对路径）。"""
    from core.session.session_format import expand_session_rel

    base = Path(session_dir)
    ws = str(workspace_dir) if workspace_dir else None

    def resolve(rel: str) -> str:
        return expand_session_rel(base, rel, workspace_dir=ws) or str(rel)

    return resolve


def _attach_image_refs(block: dict) -> None:
    """新格式 tool_result：从 content 图片块派生 UI 用 ``_meta.image_refs``。

    只是下发视图的派生字段，不落盘；旧会话已有 image_refs 时保持原值。
    """
    content = block.get("content")
    if not isinstance(content, list):
        return
    block_meta = block.get("_meta") if isinstance(block.get("_meta"), dict) else {}
    if block_meta.get("image_refs"):
        return
    refs: list[dict] = []
    for sub in content:
        if not isinstance(sub, dict) or sub.get("type") != "image":
            continue
        sub_meta = sub.get("_meta") if isinstance(sub.get("_meta"), dict) else {}
        source = sub.get("source") if isinstance(sub.get("source"), dict) else {}
        path = str(sub_meta.get("path") or source.get("path") or sub.get("path") or "")
        if not path:
            continue
        ref: dict = {"path": path}
        media = str(sub_meta.get("media_type") or source.get("media_type") or "")
        if media:
            ref["media_type"] = media
        refs.append(ref)
    if refs:
        if not isinstance(block.get("_meta"), dict):
            block_meta = {}
            block["_meta"] = block_meta
        block_meta["image_refs"] = refs


def _truncate_inline_content(block: dict, *, full_content: bool) -> None:
    """内联内容按 UI 显示上限截断（列表只截文本块），并派生图片列表。"""
    inline = block.get("content")
    if full_content or not isinstance(inline, list):
        return
    for sub in inline:
        if isinstance(sub, dict) and sub.get("type") == "text":
            text = sub.get("text")
            if isinstance(text, str) and len(text) > _UI_TOOL_RESULT_MAX_CHARS:
                sub["text"] = truncate_result(text, _UI_TOOL_RESULT_MAX_CHARS)


def _ui_history_from_runner(runner, *, workspace_dir=None) -> list[dict] | None:
    """运行中会话的内存消息 → UI 历史视图；无 runner 返回 None。

    切到正在运行的会话时直接对接内存状态，不再等 checkpoint 把 commits
    写进 index.json（回合中工具批只 flush jsonl，块级 _meta 会滞后）。
    过滤规则与 ``load_history_messages`` 对齐：摘要 / 压缩事件 / 动态上下文 /
    收尾消息不进聊天界面；图片一律转路径视图，不把 base64 发给前端
    （与磁盘视图同口径），新格式会话相对 ``source.path`` 展开为工作区相对路径。

    深拷贝：回填工具结果会就地改写 content，绝不能落到 live 消息上。
    """
    session = getattr(runner, "session", None)
    messages = getattr(session, "messages", None)
    if not isinstance(messages, list) or not messages:
        # 空列表视同不可用：会话加载失败时磁盘历史更可信
        return None
    session_dir = getattr(session, "session_dir", None) or getattr(runner, "session_dir", None)
    resolver = session_path_resolver(session_dir, workspace_dir) if session_dir else None
    source_messages: list[dict]
    if getattr(session, "_new_format", False) is True and session_dir:
        # 新格式内存 messages 是压缩后的模型视图，压缩前的历史只在 messages.jsonl；
        # 以磁盘全量历史为底，再用内存版本按 id 覆盖（含未落盘尾部）。
        try:
            disk = load_history_messages(session_dir)
        except Exception:  # noqa: BLE001 —— 磁盘不可读时退回内存视图
            logger.warning("[session] 读取磁盘历史失败: %s", session_dir, exc_info=True)
            disk = []
        if disk:
            merged: list[dict] = [copy.deepcopy(m) for m in disk]
            index_by_id: dict[str, int] = {}
            for idx, msg in enumerate(merged):
                meta = msg.get("_meta")
                mid = str(meta.get("id") or "") if isinstance(meta, dict) else ""
                if mid:
                    index_by_id[mid] = idx
            for msg in messages:
                if not isinstance(msg, dict) or not is_ui_history_message(msg):
                    continue
                meta = msg.get("_meta")
                mid = str(meta.get("id") or "") if isinstance(meta, dict) else ""
                if mid and mid in index_by_id:
                    merged[index_by_id[mid]] = copy.deepcopy(msg)
                else:
                    merged.append(copy.deepcopy(msg))
                    if mid:
                        index_by_id[mid] = len(merged) - 1
            source_messages = merged
        else:
            source_messages = [
                m for m in messages
                if isinstance(m, dict) and is_ui_history_message(m)
            ]
    else:
        source_messages = [
            m for m in messages
            if isinstance(m, dict) and is_ui_history_message(m)
        ]
    view: list[dict] = []
    for msg in source_messages:
        copied = copy.deepcopy(msg)
        copied["content"] = ui_image_content(copied.get("content"), path_resolver=resolver)
        view.append(copied)
    return view


def _resolve_tool_results_for_session(messages: list[dict], session_dir: Path,
                                      workspace_uuid: str = "",
                                      full_content: bool = False) -> None:
    """从外部文件按需读取工具结果内容，注入到消息中。

    用于前端渲染历史会话。新格式按 ``tool_use_id`` 推导
    ``tool-results/{safe}.txt`` 与回复 JSON；旧格式 ``output_path`` / 会话根 /
    ``exec_*`` / legacy cache 兼容兜底。同时给已回答的 ask_user tool_use 块添加
    ``_meta.answered`` 标记；带图 content 块派生 ``_meta.image_refs`` 供前端显示。

    ``full_content=True`` 不做显示截断（执行详情要求完整内容）。
    """
    from core.session.session_format import apply_reply_overlay
    from core.tool_output import find_tool_output_file, find_tool_result_file

    session_dir = Path(session_dir)
    try:
        apply_reply_overlay(messages, session_dir)
    except Exception:  # noqa: BLE001 —— 回复叠加失败不阻断历史显示
        logger.warning("[session] 回复文件叠加失败: %s", session_dir, exc_info=True)

    # 第一遍：收集已回答的 ask_user tool_use_id
    answered_ask_user_ids = set()
    for msg in messages:
        if msg.get("role") != "user":
            continue
        content = msg.get("content", "")
        if not isinstance(content, list):
            continue
        for block in content:
            # 已回答 = ask_user_completed == True（用户已提交答案）
            if block.get("type") == "tool_result" and block.get("_meta", {}).get("ask_user_completed") is True:
                tool_use_id = block.get("tool_use_id") or block.get("tool_call_id")
                if tool_use_id:
                    answered_ask_user_ids.add(tool_use_id)

    # 第二遍：处理工具结果 + 标记已回答的 ask_user
    for msg in messages:
        content = msg.get("content", "")
        if not isinstance(content, list):
            continue

        # 标记已回答的 ask_user tool_use/tool_call
        if msg.get("role") == "assistant":
            for block in content:
                # 同时检查 tool_use 和 tool_call 两种类型
                if block.get("type") in ("tool_use", "tool_call") and block.get("id") in answered_ask_user_ids:
                    if "_meta" not in block:
                        block["_meta"] = {}
                    block["_meta"]["answered"] = True

        # 处理工具结果
        if msg.get("role") == "user":
            for block in content:
                if block.get("type") != "tool_result":
                    continue

                # 从 block 级别的 _meta 读取内部元数据
                block_meta = block.get("_meta") if isinstance(block.get("_meta"), dict) else {}
                output_path = str(block_meta.get("output_path") or "")
                truncated = block_meta.get("truncated", False)
                tool_use_id = str(
                    block.get("tool_use_id") or block.get("tool_call_id") or ""
                )

                # 已有内容（如错误信息）跳过；例外：旧会话已回答的 ask_user
                # （jsonl 保留占位、答案在外部文件，必须读文件恢复）。
                # 新格式结算卡已由回复 JSON 叠加进 content，不再有 output_path。
                answered = block_meta.get("ask_user_completed") is True and bool(output_path)
                reply_done = block_meta.get("ask_user_completed") is True and not output_path
                if (block.get("content") or reply_done) and not answered:
                    inline = block["content"]
                    if not full_content and isinstance(inline, str) \
                            and len(inline) > _UI_TOOL_RESULT_MAX_CHARS:
                        block["content"] = truncate_result(
                            inline, _UI_TOOL_RESULT_MAX_CHARS)
                    elif isinstance(inline, list):
                        _truncate_inline_content(block, full_content=full_content)
                        has_inline_text = any(
                            isinstance(sub, dict) and sub.get("type") == "text"
                            and sub.get("text") for sub in inline
                        )
                        if truncated and (full_content or not has_inline_text):
                            file_path = find_tool_result_file(
                                session_dir, tool_use_id, output_path, ext="txt",
                                workspace_uuid=workspace_uuid, key=session_dir.name,
                            )
                            if file_path is not None:
                                try:
                                    file_content = file_path.read_text(
                                        encoding="utf-8", errors="replace")
                                except OSError:
                                    file_content = ""
                                if file_content:
                                    if full_content:
                                        images = [
                                            sub for sub in inline
                                            if isinstance(sub, dict)
                                            and sub.get("type") == "image"
                                        ]
                                        if images:
                                            block["content"] = [
                                                {"type": "text", "text": file_content},
                                                *images,
                                            ]
                                        else:
                                            block["content"] = file_content
                                    else:
                                        block["content"] = _prepend_truncated_guide(
                                            inline, file_content, block_meta, file_path,
                                            session_dir, output_path,
                                        )
                    _attach_image_refs(block)
                    continue
                file_size = block_meta.get("file_size", 0)

                # 从外部文件读取。commits 只在 checkpoint 重写：回合进行中
                # （或进程异常退出）刷新页面时，新结果的 output_path 还不在
                # 提交视图里。新格式按 tool_use_id 推导 tool-results/{safe}.txt；
                # 旧格式按 {tool_use_id}.json/.txt 命名兜底。
                if output_path:
                    file_path = (session_dir / output_path).resolve()
                    # W10: output_path 来自会话文件 _meta，篡改可能穿越 session 目录 → 拒绝
                    if not file_path.is_relative_to(session_dir.resolve()):
                        block["content"] = f"[非法 output_path: {output_path}]"
                        continue
                    if not file_path.exists():
                        # 尝试在子代理执行目录中查找（exec_* 位于 session 目录内）
                        exec_dirs = list(session_dir.glob("exec_*"))
                        found = False
                        for exec_dir in exec_dirs:
                            candidate = (exec_dir / output_path).resolve()
                            if candidate.is_relative_to(exec_dir.resolve()) and candidate.exists():
                                file_path = candidate
                                found = True
                                break
                        if not found:
                            # 新布局：输出文件在 tool-results/ 或 cache/tool_output/{session}/ 下
                            found_path = find_tool_output_file(
                                session_dir, output_path,
                                workspace_uuid=workspace_uuid, key=session_dir.name,
                            )
                            if found_path is None:
                                block["content"] = f"[工具输出文件不存在: {output_path}]"
                                continue
                            file_path = found_path
                else:
                    file_path = find_tool_result_file(
                        session_dir, tool_use_id, "", ext="txt",
                        workspace_uuid=workspace_uuid, key=session_dir.name,
                    )
                    if file_path is None and tool_use_id \
                            and Path(tool_use_id).name == tool_use_id:
                        for name in (f"{tool_use_id}.json", f"{tool_use_id}.txt"):
                            found_path = find_tool_output_file(
                                session_dir, name,
                                workspace_uuid=workspace_uuid, key=session_dir.name,
                            )
                            if found_path is not None:
                                output_path, file_path = name, found_path
                                break
                    if file_path is None:
                        block["content"] = "[工具输出文件路径缺失]"
                        continue

                try:
                    file_content = file_path.read_text(encoding='utf-8', errors='replace')
                except Exception as e:
                    block["content"] = f"[读取工具输出失败: {e}]"
                    continue

                # 多模态结果（图片）：只取文本部分，不把 base64 塞给前端
                if file_path.suffix.lower() == ".json":
                    multimodal_text = _multimodal_result_text(file_content)
                    if multimodal_text is not None:
                        block["content"] = (multimodal_text if full_content
                                            else truncate_result(multimodal_text, 100_000))
                        continue

                if full_content:
                    block["content"] = file_content
                    continue

                display_path = output_path
                if not display_path:
                    try:
                        display_path = file_path.resolve().relative_to(
                            session_dir.resolve()).as_posix()
                    except ValueError:
                        display_path = str(file_path)

                # 截断显示（前端不需要完整内容）
                if truncated:
                    truncated_content = truncate_middle(file_content,
                                                        _UI_TOOL_RESULT_TRUNCATED_TOKENS)
                    if not file_size:
                        file_size = len(file_content)
                    guide = (
                        f"\n\n---\n"
                        f"[提示] 工具输出过长（{file_size:,} 字符），已截断显示。\n"
                        f"完整输出保存在文件: {display_path}。"
                    )
                    block["content"] = truncated_content + guide
                else:
                    # 正常输出：限制显示体积（前端一个气泡装不下更多，读全量用
                    # read_tool_result；下拉 50 条 × 100K 曾经是卡顿主因之一）
                    block["content"] = truncate_result(
                        file_content, _UI_TOOL_RESULT_MAX_CHARS)


def _prepend_truncated_guide(inline: list, file_content: str,
                             block_meta: dict, file_path: Path,
                             session_dir: Path, output_path: str) -> list:
    """含图外置文本的截断展示：把截断文本 + 提示放到图片块前面。"""
    file_size = block_meta.get("file_size", 0)
    if not file_size:
        file_size = len(file_content)
    display_path = output_path
    if not display_path:
        try:
            display_path = file_path.resolve().relative_to(session_dir.resolve()).as_posix()
        except ValueError:
            display_path = str(file_path)
    text = truncate_middle(file_content, _UI_TOOL_RESULT_TRUNCATED_TOKENS)
    text += (
        f"\n\n---\n"
        f"[提示] 工具输出过长（{file_size:,} 字符），已截断显示。\n"
        f"完整输出保存在文件: {display_path}。"
    )
    images = [sub for sub in inline
              if isinstance(sub, dict) and sub.get("type") == "image"]
    return [{"type": "text", "text": text}, *images]

