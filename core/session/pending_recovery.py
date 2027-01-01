"""会话加载时的待答崩溃恢复编排（只供 live runner 加载 / 切换会话调用）。

流程：读 ``pending.json`` → 调 ``core.pending.recovery`` 纯函数生成修复指令 →
为缺失的 ``tool_use`` 补一条明确区分「未执行 / 结果未知」的 ``tool_result`` →
补齐卡片级审计 → 清空 ``pending.json``。不重放任何工具；只读历史加载不调用。
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

from core.pending.recovery import (
    ACTION_APPEND_RESULT,
    ACTION_AUDIT_DECIDED,
    ACTION_CLEAR_STORE,
    recovery_directives,
)
from core.pending.store import load_pending_items, pending_path
from core.security.permission_state import append_permission_audit, audit_action_fields

logger = logging.getLogger(__name__)

NOT_EXECUTED_APPROVAL_TEXT = "会话已中断，该操作未执行。"
NOT_EXECUTED_QUESTION_TEXT = "会话已中断，该提问未得到回答。"
NOT_EXECUTED_WORKFLOW_TEXT = "会话已中断，该表单未提交。"
UNKNOWN_OUTCOME_TEXT = "操作结果未知（执行期间会话中断），请先核实外部状态后再重试。"

_RECOVERY_LOCK = threading.RLock()


def _directive_text(directive: dict[str, Any]) -> str:
    if directive.get("unknown_outcome"):
        return UNKNOWN_OUTCOME_TEXT
    kind = str(directive.get("kind") or "")
    outcome = str(directive.get("outcome") or "")
    if kind == "question":
        result_text = str(directive.get("result_text") or "").strip()
        if outcome == "answered" and result_text:
            return result_text
        return NOT_EXECUTED_QUESTION_TEXT
    if kind == "workflow_inputs":
        return NOT_EXECUTED_WORKFLOW_TEXT
    if kind == "approval":
        if outcome == "denied":
            return "会话已中断，该操作未执行（已拒绝）。"
        if outcome == "aborted":
            return "会话已中断，该操作未执行（用户已终止任务）。"
        if outcome == "expired":
            return "会话已中断，该操作未执行（审批超时）。"
        return NOT_EXECUTED_APPROVAL_TEXT
    return NOT_EXECUTED_QUESTION_TEXT


def _collect_message_state(messages: list[dict]) -> tuple[set[str], dict[str, int], set[str]]:
    """返回 (已有 tool_result 的 tool_use_id 集合, 每个 assistant 消息的 index 映射, tool_use_id 集合)。"""
    answered: set[str] = set()
    tool_uses: set[str] = set()
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        role = msg.get("role")
        for block in content:
            if not isinstance(block, dict):
                continue
            if role == "user" and block.get("type") == "tool_result":
                tid = str(block.get("tool_use_id") or "")
                if tid:
                    answered.add(tid)
            elif role == "assistant" and block.get("type") == "tool_use":
                tid = str(block.get("id") or "")
                if tid:
                    tool_uses.add(tid)
    return answered, tool_uses


def _assistant_index_by_tool_use(messages: list[dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tid = str(block.get("id") or "")
                if tid and tid not in out:
                    out[tid] = idx
    return out


def _read_card_audit_events(session_dir: Path | None) -> list[dict[str, Any]]:
    if session_dir is None:
        return []
    path = Path(session_dir) / "approval_audit.jsonl"
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and record.get("level") == "card":
                    events.append(record)
    except OSError:
        return []
    return events


def _append_missing_audit(
    session_dir: Path | None,
    directive: dict[str, Any],
    item_by_request: dict[str, Any],
) -> None:
    if session_dir is None:
        return
    request_id = str(directive.get("request_id") or "")
    if not request_id:
        return
    events = _read_card_audit_events(session_dir)
    asked = any(
        e.get("event") == "asked" and e.get("request_id") == request_id
        for e in events
    )
    decided = any(
        e.get("event") == "decided" and e.get("request_id") == request_id
        for e in events
    )
    item = item_by_request.get(request_id)
    payload = getattr(item, "payload", None) if item is not None else None
    payload = payload if isinstance(payload, dict) else {}
    permission = payload.get("permission") if isinstance(payload.get("permission"), dict) else payload
    permission = permission if isinstance(permission, dict) else {}
    action = str(permission.get("command") or "")
    base = {
        "source": "restart",
        "level": "card",
        "request_id": request_id,
        "decision_id": str(permission.get("decision_id") or ""),
        "tool": str(permission.get("tool") or directive.get("tool_name") or ""),
        "kind": str(permission.get("kind") or "command"),
        **audit_action_fields(action),
    }
    if not asked:
        asked_data = dict(base)
        asked_data["source"] = "system"
        asked_data["deadline_ts"] = float(payload.get("deadline_ts") or 0)
        append_permission_audit(session_dir, "asked", asked_data)
    if decided:
        return
    audit = directive.get("audit") if isinstance(directive.get("audit"), dict) else {}
    if not (directive.get("audit_missing_decided") or audit):
        return
    decided_data = {
        **base,
        "source": str(audit.get("source") or "restart"),
        "decision": str(audit.get("decision") or directive.get("decision") or ""),
        "outcome": str(directive.get("outcome") or audit.get("outcome") or "interrupted"),
        "persisted": False,
        "rule_id": "",
        "reason": "restart recovery",
        "dynamic_kind": str(permission.get("dynamic_kind") or ""),
        "static_prefix": str(permission.get("static_prefix") or ""),
    }
    if audit.get("rule_maybe_persisted"):
        decided_data["rule_maybe_persisted"] = True
    append_permission_audit(session_dir, "decided", decided_data)


def _complete_orphan_asked(session_dir: Path | None, skip_ids: set[str]) -> None:
    if session_dir is None:
        return
    events = _read_card_audit_events(session_dir)
    asked: dict[str, dict[str, Any]] = {}
    decided_ids: set[str] = set()
    for e in events:
        rid = str(e.get("request_id") or "")
        if not rid:
            continue
        if e.get("event") == "asked" and rid not in asked:
            asked[rid] = e
        elif e.get("event") == "decided":
            decided_ids.add(rid)
    for rid, rec in asked.items():
        if rid in decided_ids or rid in skip_ids:
            continue
        data = {
            "source": "restart",
            "level": "card",
            "request_id": rid,
            "decision_id": str(rec.get("decision_id") or ""),
            "tool": str(rec.get("tool") or ""),
            "kind": str(rec.get("kind") or "command"),
            "action": str(rec.get("action") or ""),
            "action_len": rec.get("action_len", 0),
            "decision": "",
            "outcome": "interrupted",
            "persisted": False,
            "rule_id": "",
            "reason": "restart recovery (orphan asked)",
        }
        if rec.get("action_tail"):
            data["action_tail"] = rec["action_tail"]
        append_permission_audit(session_dir, "decided", data)


def recover_session_pending(session, hub=None) -> dict[str, Any]:
    """对 live 加载的会话执行一次幂等的待答 / 悬挂工具结果恢复。

    返回统计 dict：``appended_results`` / ``dangling_results`` / ``audits`` / ``cleared``。
    """
    stats = {
        "appended_results": 0,
        "dangling_results": 0,
        "audits": 0,
        "cleared": False,
    }
    if session is None:
        return stats
    session_dir = getattr(session, "session_dir", None)
    if session_dir is None:
        return stats
    with _RECOVERY_LOCK:
        live_ids: list[str] = []
        live_tool_use_ids: set[str] = set()
        if hub is not None:
            try:
                live_items = hub.list_items()
                live_ids = [str(it.request_id) for it in live_items]
                live_tool_use_ids = {
                    str(it.tool_use_id) for it in live_items if it.tool_use_id
                }
            except Exception:  # noqa: BLE001
                live_ids = []
                live_tool_use_ids = set()
        path = pending_path(session_dir)
        items = load_pending_items(path) if path.exists() else []
        item_by_request = {it.request_id: it for it in items}
        directives = recovery_directives(items, live_ids) if items else []
        messages = list(getattr(session, "messages", None) or [])
        answered, tool_uses = _collect_message_state(messages)
        assistant_by_tool = _assistant_index_by_tool_use(messages)

        blocks_by_assistant: dict[int, list[dict[str, Any]]] = {}
        handled_tool_use_ids: set[str] = set()
        clear_store = any(d.get("action") == ACTION_CLEAR_STORE for d in directives)
        save_failed = False

        for directive in directives:
            if directive.get("action") == ACTION_AUDIT_DECIDED:
                _append_missing_audit(session_dir, directive, item_by_request)
                stats["audits"] += 1
                continue
            if directive.get("action") != ACTION_APPEND_RESULT:
                continue
            tid = str(directive.get("tool_use_id") or "")
            if not tid:
                continue
            handled_tool_use_ids.add(tid)
            if directive.get("audit_missing_decided") or directive.get("audit"):
                _append_missing_audit(session_dir, directive, item_by_request)
                stats["audits"] += 1
            if tid in answered or tid not in tool_uses or tid not in assistant_by_tool:
                if tid not in answered and tid not in tool_uses:
                    logger.warning(
                        "[pending-recovery] pending 记录的 tool_use 不在消息中，跳过补结果: %s (%s)",
                        tid, directive.get("request_id", ""),
                    )
                continue
            idx = assistant_by_tool[tid]
            outcome = (
                "unknown" if directive.get("unknown_outcome")
                else str(directive.get("outcome") or "interrupted")
            )
            question_answered = (
                directive.get("kind") == "question"
                and outcome == "answered"
                and bool(str(directive.get("result_text") or "").strip())
            )
            block = {
                "type": "tool_result",
                "tool_use_id": tid,
                "content": _directive_text(directive),
                "is_error": not question_answered,
                "meta": {
                    "tool_name": str(directive.get("tool_name") or ""),
                    "outcome": outcome,
                },
            }
            blocks_by_assistant.setdefault(idx, []).append(block)
            answered.add(tid)
            stats["appended_results"] += 1

        # 非 pending 的悬挂 tool_use：工具已进入执行阶段 / 结果仅留内存，按「结果未知」修复
        dangling_by_assistant: dict[int, list[dict[str, Any]]] = {}
        for tid, idx in assistant_by_tool.items():
            if tid in answered or tid in handled_tool_use_ids or tid in live_tool_use_ids:
                continue
            # 跳过已失效（压缩剔除）消息
            msg = messages[idx] if 0 <= idx < len(messages) else None
            if isinstance(msg, dict) and (msg.get("meta") or {}).get("valid") is False:
                continue
            block = {
                "type": "tool_result",
                "tool_use_id": tid,
                "content": UNKNOWN_OUTCOME_TEXT,
                "is_error": True,
                "meta": {"tool_name": "", "outcome": "unknown"},
            }
            dangling_by_assistant.setdefault(idx, []).append(block)
            answered.add(tid)
            stats["dangling_results"] += 1

        # 合并两类补结果：同一 assistant 消息后的 tool_result 放一条 user 消息
        merged: dict[int, list[dict[str, Any]]] = {}
        for src in (blocks_by_assistant, dangling_by_assistant):
            for idx, blocks in src.items():
                merged.setdefault(idx, []).extend(blocks)

        if merged:
            for idx in sorted(merged.keys(), reverse=True):
                blocks = merged[idx]
                role_msg = messages[idx] if 0 <= idx < len(messages) else None
                if isinstance(role_msg, dict):
                    for block in blocks:
                        if not block.get("meta", {}).get("tool_name"):
                            for use in role_msg.get("content") or []:
                                if isinstance(use, dict) and use.get("id") == block["tool_use_id"]:
                                    block["meta"]["tool_name"] = str(use.get("name") or "")
                                    break
                session.insert_message(idx + 1, "user", blocks, flush=False)
            try:
                session.save(force=True)
            except Exception:  # noqa: BLE001 —— 保存失败保留 pending.json，下次启动重试恢复
                save_failed = True
                logger.exception("[pending-recovery] 保存恢复结果失败: %s", session_dir)

        skip_ids = set(live_ids) | {it.request_id for it in items}
        _complete_orphan_asked(session_dir, skip_ids)

        if clear_store and not live_ids and not save_failed:
            try:
                path.unlink(missing_ok=True)
                stats["cleared"] = True
            except OSError:
                logger.warning("[pending-recovery] 清理 pending.json 失败: %s", path)
        elif not items and path.exists() and not save_failed:
            # 空 items 的临时文件：无记录且无 live 时清理
            try:
                if not live_ids:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and not raw.get("items"):
                        path.unlink(missing_ok=True)
                        stats["cleared"] = True
            except Exception:  # noqa: BLE001 —— 损坏文件由 load_pending_items 记录警告
                pass
    return stats


__all__ = [
    "NOT_EXECUTED_APPROVAL_TEXT",
    "NOT_EXECUTED_QUESTION_TEXT",
    "NOT_EXECUTED_WORKFLOW_TEXT",
    "UNKNOWN_OUTCOME_TEXT",
    "recover_session_pending",
]
