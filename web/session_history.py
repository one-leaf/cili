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
)

logger = logging.getLogger(__name__)

_UI_TOOL_RESULT_MAX_CHARS = 20_000
_UI_TOOL_RESULT_TRUNCATED_TOKENS = 2_000
def _is_workflow_step_prompt(content) -> bool:
    """工作流步骤的 user 提示词（由 WorkflowRunner 生成）；兼容旧版前缀。"""
    from core.media.text_extract import message_text
    text = message_text(content, strip=False).strip()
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
    messages = step_session.get_valid_messages()
    start = -1
    for index, message in enumerate(messages):
        if message.get("role") == "user" and _is_workflow_step_prompt(message.get("content")):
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
def _ui_history_from_runner(runner) -> list[dict] | None:
    """运行中会话的内存消息 → UI 历史视图；无 runner 返回 None。

    切到正在运行的会话时直接对接内存状态，不再等 checkpoint 把 commits
    写进 index.json（回合中工具批只 flush jsonl，块级 _meta 会滞后）。
    过滤规则与 ``load_history_messages`` 对齐：摘要 / 压缩事件 / 动态上下文 /
    收尾消息不进聊天界面；图片一律转路径视图，不把 base64 发给前端
    （与磁盘视图同口径）。

    深拷贝：回填工具结果会就地改写 content，绝不能落到 live 消息上。
    """
    session = getattr(runner, "session", None)
    messages = getattr(session, "messages", None)
    if not isinstance(messages, list) or not messages:
        # 空列表视同不可用：会话加载失败时磁盘历史更可信
        return None
    view: list[dict] = []
    for msg in list(messages):
        if not isinstance(msg, dict) or not is_ui_history_message(msg):
            continue
        copied = copy.deepcopy(msg)
        copied["content"] = ui_image_content(copied.get("content"))
        view.append(copied)
    return view
def _resolve_tool_results_for_session(messages: list[dict], session_dir: Path,
                                      workspace_uuid: str = "",
                                      full_content: bool = False) -> None:
    """从外部文件按需读取工具结果内容，注入到消息中。

    用于前端渲染历史会话。Session 中只存元信息，内容保存在外部文件。
    此函数从文件读取内容并注入到消息中，供前端渲染。
    同时给已回答的 ask_user tool_use 块添加 _meta.answered 标记。

    ``full_content=True`` 不做显示截断（导出/导入要求完整内容）。
    """
    from core.tool_output import find_tool_output_file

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
                block_meta = block.get("_meta", {})
                output_path = block_meta.get("output_path", "")
                truncated = block_meta.get("truncated", False)

                # 已有内容（如错误信息）跳过；例外：已回答的 ask_user
                # （jsonl 保留占位、答案在外部文件，必须读文件恢复）
                answered = block_meta.get("ask_user_completed") is True and bool(output_path)
                if block.get("content") and not answered:
                    # 内联内容同样按显示上限截断：历史里堆积的大结果不该整段进 DOM
                    inline = block["content"]
                    if not full_content and isinstance(inline, str) \
                            and len(inline) > _UI_TOOL_RESULT_MAX_CHARS:
                        block["content"] = truncate_result(
                            inline, _UI_TOOL_RESULT_MAX_CHARS)
                    continue
                file_size = block_meta.get("file_size", 0)

                # 从外部文件读取。commits 只在 checkpoint 重写：回合进行中
                # （或进程异常退出）刷新页面时，新结果的 output_path 还不在
                # 提交视图里。工具输出按 {tool_use_id}.txt/.json 命名，按约定兜底。
                if not output_path:
                    tool_use_id = block.get("tool_use_id") or block.get("tool_call_id") or ""
                    for name in (f"{tool_use_id}.json", f"{tool_use_id}.txt"):
                        found_path = find_tool_output_file(
                            session_dir, name,
                            workspace_uuid=workspace_uuid, key=session_dir.name,
                        )
                        if found_path is not None:
                            output_path, file_path = name, found_path
                            break
                    else:
                        block["content"] = "[工具输出文件路径缺失]"
                        continue
                else:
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
                            # 新布局：输出文件在 cache/tool_output/{session}/ 下
                            found_path = find_tool_output_file(
                                session_dir, output_path,
                                workspace_uuid=workspace_uuid, key=session_dir.name,
                            )
                            if found_path is None:
                                block["content"] = f"[工具输出文件不存在: {output_path}]"
                                continue
                            file_path = found_path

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

                # 截断显示（前端不需要完整内容）
                if truncated:
                    truncated_content = truncate_middle(file_content,
                                                        _UI_TOOL_RESULT_TRUNCATED_TOKENS)
                    if not file_size:
                        file_size = len(file_content)
                    guide = (
                        f"\n\n---\n"
                        f"[提示] 工具输出过长（{file_size:,} 字符），已截断显示。\n"
                        f"完整输出保存在文件: {output_path}。"
                    )
                    block["content"] = truncated_content + guide
                else:
                    # 正常输出：限制显示体积（前端一个气泡装不下更多，读全量用
                    # read_tool_result；下拉 50 条 × 100K 曾经是卡顿主因之一）
                    block["content"] = truncate_result(
                        file_content, _UI_TOOL_RESULT_MAX_CHARS)

