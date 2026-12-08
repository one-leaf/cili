"""动态上下文：记忆/接口 baseline、环境 system 消息与旧会话只读叠加。

写入规则见设计稿 3.1–3.3：
- 记忆/接口能力是参考内容，作为首条 user 的 ``<system-reminder>`` block；
- 项目指令/工作流面板是普通 text block，位于真实输入之前；
- 环境是 ``role:"system"`` 消息，插在首条 user 与其附件之后；
- 旧会话不迁移，只在请求视图里叠加（不写 jsonl / index / metadata）。
"""

from __future__ import annotations

import difflib
import logging

logger = logging.getLogger(__name__)

DYNAMIC_SNAPSHOT_KEY = "dynamic_context"
PENDING_SYSTEM_DIFF_KEY = "pending_system_diff"
PENDING_EVENTS_KEY = "pending_system_events"


# ─── 内容收集 ────────────────────────────────────────────────────────


def _tool_names(runner) -> list[str]:
    active = getattr(runner, "_active_tools", None) or getattr(runner, "tools", [])
    return [getattr(tool, "name", "") for tool in active if getattr(tool, "name", "")]


def _memory_block(runner) -> str:
    names = _tool_names(runner)
    if "memory" not in names:
        return ""
    from core.prompt_sections import build_memory_section

    text = build_memory_section(getattr(runner, "workspace_uuid", "") or "", names)
    if not text:
        return ""
    return f"<system-reminder>\n<memory>\n{text}\n</memory>\n</system-reminder>"


def _interface_block(runner) -> str:
    from core.interface_profile import render_capability_section, resolve_profile

    profile = resolve_profile(runner)
    if profile is None:
        return ""
    text = render_capability_section(profile)
    if not text:
        return ""
    return (
        "<system-reminder>\n<interface_caps>\n"
        f"{text}\n</interface_caps>\n</system-reminder>"
    )


def _environment_text(runner) -> str:
    from core.prompt_builder import build_dynamic_prompt

    try:
        parts = build_dynamic_prompt(runner)
    except Exception:  # noqa: BLE001 —— 环境段生成失败不应阻断回合/压缩
        logger.debug("[dynamic_context] 环境段生成失败", exc_info=True)
        return ""
    return "\n\n".join(parts)


def gather(runner) -> dict[str, list[str]]:
    """收集当前动态内容：记忆/接口提醒 + user 层（项目指令/工作流面板）+ 环境。

    ``user_layer_blocks`` 存的是**文本**；``messages[0]["_meta"]["user_layer_blocks"]``
    存的是**下标**。同名不同容器，别混用。
    """
    user_blocks = [block for block in (_memory_block(runner), _interface_block(runner)) if block]
    environment = _environment_text(runner)
    return {
        "user_blocks": user_blocks,
        "user_layer_blocks": [
            block["text"] for block in _project_blocks(runner) if block.get("type") == "text"
        ],
        "system_blocks": [environment] if environment else [],
    }


# ─── 消息形状 ────────────────────────────────────────────────────────


def _to_blocks(content) -> list[dict]:
    if isinstance(content, list):
        return [dict(block) if isinstance(block, dict) else {"type": "text", "text": str(block)}
                for block in content]
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if content is None:
        return []
    return [{"type": "text", "text": str(content)}]


def _project_blocks(runner) -> list[dict]:
    build = getattr(runner, "_build_user_layer_blocks", None)
    if not callable(build):
        return []
    return list(build() or [])


def _injected_blocks(runner) -> tuple[list[dict], list[int]]:
    """全部注入 block + 其中的 user 层（项目指令/工作流面板）下标。"""
    snapshot = gather(runner)                   # 单一来源，避免与 diff 基准漂移
    texts = snapshot["user_blocks"] + snapshot["user_layer_blocks"]
    blocks = [{"type": "text", "text": text} for text in texts]
    return blocks, list(range(len(snapshot["user_blocks"]), len(blocks)))


def _first_text_index(blocks: list[dict], start: int) -> int | None:
    for i in range(start, len(blocks)):
        if blocks[i].get("type") == "text":
            return i
    return None


def _first_user_index(messages: list[dict]) -> int | None:
    from core.session import is_message_in_context

    for i, msg in enumerate(messages):
        if msg.get("role") == "user" and is_message_in_context(msg):
            return i
    return None


def _env_index_after_first(messages: list[dict], first_idx: int) -> int:
    idx = first_idx + 1
    while idx < len(messages):
        meta = messages[idx].get("_meta") or {}
        if messages[idx].get("role") == "user" and (
            meta.get("attachment") or meta.get("separate")
        ):
            idx += 1
            continue
        break
    return idx


def _tail_user_index(messages: list[dict]) -> int | None:
    """最后一条有效、非摘要的 user 消息（回合开始的新输入/附件）。"""
    from core.session import is_message_in_context

    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        meta = msg.get("_meta") or {}
        if msg.get("role") == "user" and not meta.get("summary") and is_message_in_context(msg):
            return i
    return None


# ─── 写入 / 叠加 ─────────────────────────────────────────────────────


def _save_snapshot(session, snapshot: dict) -> None:
    session.metadata[DYNAMIC_SNAPSHOT_KEY] = {
        "user_blocks": list(snapshot.get("user_blocks") or []),
        "user_layer_blocks": list(snapshot.get("user_layer_blocks") or []),
        "system_blocks": list(snapshot.get("system_blocks") or []),
    }


def _clear_overlay(runner) -> None:
    runner._overlay_blocks = None
    runner._overlay_user_layer = []
    runner._overlay_env = ""


def overlay_messages(runner) -> list[dict]:
    """旧会话的只读请求视图：每次请求按当前消息重新叠加 baseline / 项目指令 / 环境。

    不能缓存整份消息列表——回合中新增的 assistant / tool_result 必须立刻可见；
    ``get_messages_with_header()`` 返回的顶层 dict / block 是副本可改写，但
    ``tool_result`` 的嵌套 ``content`` 列表仍与会话本体共享——要改它必须先
    ``list(...)`` 复制（见 ``image_pipeline._project_content`` / ``_retire_carrier``）。
    """
    messages = [dict(msg) for msg in runner.context.get_messages_with_header()]
    first_idx = _first_user_index(messages)
    if first_idx is None:
        return messages

    injected = list(getattr(runner, "_overlay_blocks", None) or [])
    if injected:
        first = dict(messages[first_idx])
        original = _to_blocks(first.get("content"))
        blocks = [dict(block) for block in injected] + original
        meta = dict(first.get("_meta") or {})
        meta["injected_blocks"] = list(range(len(injected)))
        meta["user_layer_blocks"] = list(getattr(runner, "_overlay_user_layer", None) or [])
        meta["real_input_block"] = _first_text_index(blocks, len(injected))
        first["content"] = blocks
        first["_meta"] = meta
        messages[first_idx] = first

    environment = getattr(runner, "_overlay_env", "")
    if environment:
        idx = _env_index_after_first(messages, first_idx)
        messages.insert(idx, {
            "role": "system",
            "content": environment,
            "_meta": {"dynamic_context": "baseline", "dynamic_kind": "environment"},
        })
    return messages


def ensure_baseline(runner) -> None:
    """首次请求写 baseline；旧会话构造只读 overlay；插入待发的环境 diff。"""
    session = getattr(runner, "session", None)
    if session is None:
        return
    messages = session.messages
    first_idx = _first_user_index(messages)
    if first_idx is None:
        return

    first = messages[first_idx]
    meta = first.get("_meta") or {}

    if meta.get("injected_blocks") is not None:
        _clear_overlay(runner)
        # 分支/导入的会话带有 baseline 消息但没带 metadata 快照：补建一次，
        # 否则 sync_diff 永远拿不到对比基准，后续 memory 变化不会通知模型。
        if not isinstance(session.metadata.get(DYNAMIC_SNAPSHOT_KEY), dict):
            _save_snapshot(session, gather(runner))
        insert_pending_system(session, messages)
        return

    injected, user_layer = _injected_blocks(runner)
    original = _to_blocks(first.get("content"))
    if not original:
        return
    start = len(injected)
    blocks = injected + original
    new_meta = dict(meta)
    new_meta["injected_blocks"] = list(range(start))
    new_meta["user_layer_blocks"] = user_layer
    new_meta["real_input_block"] = _first_text_index(blocks, start)

    if first_idx == 0 and "seq" not in meta and not meta.get("summary"):
        # 新会话：首次 flush 前写进 messages[0]。
        # 旧格式内联摘要（summary 无 injected_blocks）不写入，走只读叠加。
        _clear_overlay(runner)
        first["content"] = blocks
        first["_meta"] = new_meta
        session.mark_dirty()
        environment = _environment_text(runner)
        if environment:
            idx = _env_index_after_first(messages, first_idx)
            session.insert_message(
                idx, "system", environment,
                meta={"dynamic_context": "baseline", "dynamic_kind": "environment"},
            )
        _save_snapshot(session, gather(runner))
        return

    # 旧会话：只读 overlay，不写 messages / jsonl / metadata。
    # 只存注入内容，请求时按当前消息重新拼装（回合中途新增的消息也要可见）。
    runner._overlay_blocks = injected
    runner._overlay_user_layer = user_layer
    runner._overlay_env = _environment_text(runner)


def _compose_pending(session) -> tuple[str, dict]:
    """取出待发 system diff + 事件，合并成一条 system 的文本与 meta。"""
    diff = session.metadata.pop(PENDING_SYSTEM_DIFF_KEY, None)
    events = session.metadata.pop(PENDING_EVENTS_KEY, None) or []
    parts: list[str] = []
    meta: dict = {}
    if diff:
        parts.append(str(diff))
        meta.update({"dynamic_context": "diff", "dynamic_kind": "environment"})
    for event in events:
        text = str(event.get("text") or "")
        if text:
            parts.append(text)
        meta.update(event.get("meta") or {})
    return "\n\n".join(parts), meta


def insert_pending_system(session, messages: list[dict]) -> None:
    """把待发 system diff / 事件插到最新 user/附件之后（合并进同一条 system）。"""
    text, meta = _compose_pending(session)
    if not text:
        return
    anchor = _tail_user_index(messages)
    if anchor is None:
        logger.warning("[dynamic_context] 没有可锚定的 user 消息，丢弃待发 system")
        return
    idx = anchor + 1
    existing = messages[idx] if idx < len(messages) else None
    if (isinstance(existing, dict) and existing.get("role") == "system"
            and "seq" not in (existing.get("_meta") or {})
            and existing.get("content") is not None):
        # 同一边界刚插入、尚未落盘的 system：并入，避免连续 system
        content = existing.get("content")
        if isinstance(content, list):
            content.append({"type": "text", "text": text})
        else:
            existing["content"] = f"{content}\n\n{text}"
        existing.setdefault("_meta", {}).update(meta)
    else:
        session.insert_message(idx, "system", text, meta=meta)
    snapshot = session.metadata.get(DYNAMIC_SNAPSHOT_KEY)
    if isinstance(snapshot, dict) and meta.get("dynamic_kind") == "environment":
        snapshot["system_blocks"] = [text]
        session.metadata[DYNAMIC_SNAPSHOT_KEY] = snapshot


def prepare_turn_boundary(runner) -> None:
    """回合开始 / 追加 user diff 前：把仅当前请求合法的尾部 system 转 pending。"""
    session = getattr(runner, "session", None)
    if session is None:
        return
    messages = session.messages
    from core.session import is_message_in_context

    last = None
    for msg in reversed(messages):
        if is_message_in_context(msg):
            last = msg
            break
    if last is None or last.get("role") != "system":
        return
    meta = last.get("_meta") or {}
    event_keys = ("loop_warning", "budget", "context_warning")
    if not (meta.get("dynamic_context") or meta.get("scope") == "turn"
            or any(meta.get(key) for key in event_keys)):
        return
    from core.text_extract import message_text

    text = message_text(last.get("content")).strip()
    last.setdefault("_meta", {})["valid"] = False
    if meta.get("dynamic_context"):
        session.metadata[PENDING_SYSTEM_DIFF_KEY] = text
        return
    events = session.metadata.setdefault(PENDING_EVENTS_KEY, [])
    events.append({
        "text": text,
        "meta": {k: meta[k] for k in event_keys + ("scope",) if meta.get(k)},
    })


# ─── diff ────────────────────────────────────────────────────────────


def _user_layer_diff_header(old: list[str], new: list[str]) -> str:
    """按块数变化给出结论句；项目指令与工作流面板共用这个键。"""
    if new and not old:
        return "以下项目约定已生效："
    if old and not new:
        return "项目约定已全部移除，不再适用。以下为影响："
    if len(new) < len(old):
        return "项目约定有移除（见「已移除」）。未列出的部分不变："
    return "项目约定已更新（以下为差异；未列出的部分不变）："


def _diff_blocks(old: list[str], new: list[str]) -> list[str]:
    parts: list[str] = []
    for i in range(max(len(old), len(new))):
        before = old[i] if i < len(old) else ""
        after = new[i] if i < len(new) else ""
        if before == after:
            continue
        if not before:
            parts.append(f"[block {i}] 新增：\n{after}")
            continue
        if not after:
            parts.append(f"[block {i}] 已移除")
            continue
        diff = difflib.unified_diff(
            before.splitlines(), after.splitlines(), lineterm="", n=0,
        )
        changed = [
            line for line in diff
            if line[:1] in ("+", "-") and not line.startswith(("+++", "---"))
        ]
        if changed:
            parts.append(f"[block {i}]\n" + "\n".join(changed))
    return parts


def sync_diff(runner) -> None:
    """完整循环结束后按 block index 比较并追加变化（overlay 不落盘）。"""
    session = getattr(runner, "session", None)
    if session is None or getattr(runner, "_overlay_blocks", None) is not None:
        return
    snapshot = session.metadata.get(DYNAMIC_SNAPSHOT_KEY)
    if not isinstance(snapshot, dict):
        return

    current = gather(runner)
    old_user = list(snapshot.get("user_blocks") or [])
    new_user = list(current.get("user_blocks") or [])
    if new_user != old_user:
        parts = _diff_blocks(old_user, new_user)
        if parts:
            prepare_turn_boundary(runner)
            session.add_message("user", [{
                "type": "text",
                "text": "<system-reminder>\n" + "\n".join(parts) + "\n</system-reminder>",
            }], meta={"dynamic_context": "diff", "dynamic_kind": "user_reminder"})
        snapshot["user_blocks"] = new_user
        session.metadata[DYNAMIC_SNAPSHOT_KEY] = snapshot

    old_layer = list(snapshot.get("user_layer_blocks") or [])
    new_layer = list(current.get("user_layer_blocks") or [])
    if new_layer != old_layer:
        parts = _diff_blocks(old_layer, new_layer)
        if parts:
            prepare_turn_boundary(runner)
            session.add_message("user", [{
                "type": "text",
                "text": "<system-reminder>\n" + _user_layer_diff_header(old_layer, new_layer)
                        + "\n" + "\n".join(parts) + "\n</system-reminder>",
            }], meta={"dynamic_context": "diff", "dynamic_kind": "user_layer"})
        snapshot["user_layer_blocks"] = new_layer
        session.metadata[DYNAMIC_SNAPSHOT_KEY] = snapshot

    old_system = list(snapshot.get("system_blocks") or [])
    new_system = list(current.get("system_blocks") or [])
    if new_system != old_system and new_system:
        session.metadata[PENDING_SYSTEM_DIFF_KEY] = new_system[0]


def refresh_after_compact(runner) -> None:
    """full compact 之后：重插环境 baseline（尾部 user/附件之后），重置快照与 overlay。"""
    session = getattr(runner, "session", None)
    _clear_overlay(runner)
    if session is None:
        return
    from core.session import is_message_in_context

    messages = session.messages
    idx = 1  # messages[0] 是重建摘要
    while idx < len(messages) and not is_message_in_context(messages[idx]):
        idx += 1
    while (idx < len(messages) and is_message_in_context(messages[idx])
           and messages[idx].get("role") == "user"):
        idx += 1
    environment = _environment_text(runner)
    if environment:
        session.insert_message(
            idx, "system", environment,
            meta={"dynamic_context": "baseline", "dynamic_kind": "environment"},
        )
    session.metadata.pop(PENDING_SYSTEM_DIFF_KEY, None)
    session.metadata.pop(PENDING_EVENTS_KEY, None)
    _save_snapshot(session, gather(runner))


def clear_state(runner=None, session=None) -> None:
    """revert / 截断 / 分支 / 切换会话后清空快照与 overlay，下一次请求重建 baseline。

    ``runner`` 与 ``session`` 至少给一个；未加载 runner 时只清会话 metadata。
    """
    if runner is not None:
        runner._overlay_blocks = None
        runner._overlay_user_layer = []
        runner._overlay_env = ""
        if session is None:
            session = getattr(runner, "session", None)
    if session is None:
        return
    session.metadata.pop(DYNAMIC_SNAPSHOT_KEY, None)
    session.metadata.pop(PENDING_SYSTEM_DIFF_KEY, None)
    session.metadata.pop(PENDING_EVENTS_KEY, None)
