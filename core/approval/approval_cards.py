"""ask_user / 审批卡占位符流程（接口无关：Web / QQ / 微信共用）。

占位符由 ``AskUserTool.execute`` 返回带 ``conclusion=Await(kind="ask_user")`` 的
ToolResult 生成；接入端渲染问题卡，用户提交后经 ``apply_answer`` 注入答案并恢复
runner 循环。落盘的 ``_meta.ask_user_completed`` 是重启后判定「卡片是否待答」的
唯一依据。
本模块只处理状态与文本，不放工具类。
"""

from __future__ import annotations

import functools
import logging
import re
import threading
import time
from typing import Any, Iterable

from core.security.permission_rules import build_granted_rule, implied_path_rules
from core.security.permission_state import (
    append_permission_audit,
    approve_targets,
    audit_action_fields,
)
from core.time_utils import now_str

logger = logging.getLogger(__name__)

# 用户批准与看门狗超时可能同时结算同一张卡；用可重入锁把占位符写入串行化。
_SETTLE_LOCK = threading.RLock()


def _serialized(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _SETTLE_LOCK:
            return fn(*args, **kwargs)
    return wrapper

from .approval_labels import (  # noqa: E402 —— 常量与流程分离，见模块文档
    ABORT_LABEL,
    APPROVE_LABEL,
    REJECT_LABEL,
    REMEMBER_LABEL,
)
from .permission_text import mask_secrets  # noqa: E402

APPROVAL_META_KEY = "pending_approval"
DECISION_APPROVE = "approve"
DECISION_REMEMBER = "remember"
DECISION_DENY = "deny"
DECISION_ABORT = "abort"
DECISIONS = (DECISION_APPROVE, DECISION_REMEMBER, DECISION_DENY, DECISION_ABORT)

APPROVE_TEXT = "用户已允许该操作（本次会话）。可以继续执行。"
REMEMBER_TEXT = "用户已允许此类操作，并已写入工作区规则。可以继续执行。"
DENY_TEXT = "用户拒绝了该操作。请改用其他方式完成目标，不要原样重发该命令。"
ABORT_TEXT = "用户终止了当前任务。不要继续执行。"
EXPIRED_TEXT = (
    "审批超时（{window}），用户未响应，该操作未执行。"
    "不要原样重试；可换方案，或请用户重新发起。"
)


OUTCOME_FAILED = "failed"


def _block_tool_id(block: dict) -> str:
    return str(block.get("tool_use_id") or block.get("tool_call_id") or "")


def _iter_tool_result_blocks(
    session, max_messages: int | None = None,
) -> Iterable[tuple[dict, dict]]:
    """逆序产出 (消息, tool_result 块)；消息是 runner 与 session 的共享引用。

    ``max_messages`` 限制只扫描最近 N 条 user 消息——看门狗高频轮询用它避免
    长会话全量扫描；待决占位符总是位于会话尾部（循环退出后不会再追加）。
    """
    scanned = 0
    for msg in reversed(session.messages):
        if msg.get("role") != "user":
            continue
        scanned += 1
        if max_messages is not None and scanned > max_messages:
            return
        content = msg.get("content", [])
        if not isinstance(content, list):
            continue
        for block in reversed(content):
            if isinstance(block, dict) and block.get("type") == "tool_result":
                yield msg, block


def _is_pending_placeholder(meta: dict) -> bool:
    """占位符是否待用户应答。

    旧键 ``completed`` 只可能出现在迁移前的会话里（启动迁移会把它们拆成
    ``status`` / ``ask_user_completed``），保留回退是为了迁移未跑完的进程也能工作。
    """
    if "ask_user_completed" in meta:
        return meta.get("ask_user_completed") is False
    return meta.get("completed") is False


def _valid_reply_for(session, tool_use_id: str) -> dict | None:
    """读取当前会话的有效回复 JSON（缺失/损坏/不符返回 None）。"""
    if not tool_use_id:
        return None
    session_dir = getattr(session, "session_dir", None)
    if not session_dir:
        return None
    from core.session.session_format import read_reply_json

    return read_reply_json(session_dir, tool_use_id)


def _find_pending_block(session, max_messages: int | None = None) -> dict | None:
    """最后一个未完成的占位 tool_result 块（ask_user 或审批卡）。

    占位行仍标 pending 但已有有效回复文件（例如刚写盘、内存重载）视为已结算。
    """
    for _msg, block in _iter_tool_result_blocks(session, max_messages=max_messages):
        meta = block.get("_meta") or {}
        if not _is_pending_placeholder(meta):
            continue
        tid = _block_tool_id(block)
        if tid and _valid_reply_for(session, tid) is not None:
            continue
        return block
    return None


def _find_tool_result_block(session, tool_use_id: str) -> dict | None:
    for _msg, block in _iter_tool_result_blocks(session):
        if _block_tool_id(block) == tool_use_id:
            return block
    return None


def _find_tool_use_block(session, tool_use_id: str) -> dict | None:
    for msg in session.messages:
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content", [])
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") in ("tool_use", "tool_call") and block.get("id") == tool_use_id:
                return block
    return None


def _questions_of(session, tool_use_id: str) -> list[dict]:
    block = _find_tool_use_block(session, tool_use_id)
    if not block:
        return []
    return list((block.get("input") or {}).get("questions") or [])


def _is_legacy_approval_card(questions: list[dict]) -> bool:
    """旧审批卡（无 kind/payload）：header + 审批选项标签双重判定。

    只看 header 会把模型恰好用「权限确认」当 header 的普通提问卡误判为审批；
    旧审批卡一定带「允许本次会话」选项，用它作为第二重信号。
    """
    if not questions:
        return False
    q = questions[0]
    if str(q.get("header") or "") != "权限确认":
        return False
    labels = {str(o.get("label") or "") for o in (q.get("options") or [])
              if isinstance(o, dict)}
    return APPROVE_LABEL in labels


def classify_pending(session, permission_store=None) -> tuple[str, str] | None:
    """返回 ("approval"|"question"|"workflow_inputs", tool_use_id)；无待决占位符时返回 None。

    审批判定优先级：显式 `_meta.kind=="approval"` / `pending_approval` 载荷 →
    旧审批卡（header + 审批标签）→ 卡片自身类型 → PermissionStore 残留兜底。
    """
    block = _find_pending_block(session)
    if block is None:
        return None
    tool_use_id = _block_tool_id(block)
    meta = block.get("_meta") or {}
    if meta.get("kind") == "approval" or APPROVAL_META_KEY in meta:
        return "approval", tool_use_id
    questions = _questions_of(session, tool_use_id)
    if _is_legacy_approval_card(questions):
        return "approval", tool_use_id
    # 卡片自身先定类型，再看 store 残留：单槽 pending 可能因竞态没清掉，不能让一张
    # 提问卡被残留 pending 劫持成审批——那会把用户答案按「未知文本=拒绝」处理掉。
    if meta.get("kind") == "workflow_inputs" or "workflow_inputs" in meta:
        return "workflow_inputs", tool_use_id
    if meta.get("kind") == "question" or meta.get("tool_name") == "ask_user":
        return "question", tool_use_id
    if permission_store is not None and getattr(permission_store, "pending", None):
        return "approval", tool_use_id
    return None


def find_pending_ask_user(session) -> str | None:
    """查找最后一个待回答的 ask_user / 审批 / 工作流运行表单占位 tool_result。

    占位符由 _execute_tool 生成：user 消息中的 tool_result 块带
    ``_meta.ask_user_completed=False`` 且 ``_meta.tool_name="ask_user"``
    （旧会话回退读 ``_meta.completed=False``）；工作流表单占位带
    ``_meta.kind="workflow_inputs"``。
    """
    block = _find_pending_block(session)
    if block is None:
        return None
    meta = block.get("_meta") or {}
    if meta.get("tool_name") != "ask_user" and meta.get("kind") not in (
            "approval", "workflow_inputs"):
        return None
    return _block_tool_id(block) or None


def find_pending_approval(session, *, max_messages: int | None = 200) -> dict[str, Any] | None:
    """返回最近一条未结算的审批占位（含载荷/期限/接口），无则 None。

    ``max_messages`` 默认只看最近 200 条 user 消息（看门狗高频调用）；
    调用方需要全量扫描时传 ``None``。
    """
    block = _find_pending_block(session, max_messages=max_messages)
    if block is None:
        return None
    meta = block.get("_meta") or {}
    permission = meta.get(APPROVAL_META_KEY)
    if meta.get("kind") != "approval" and not permission:
        return None
    return {
        "tool_use_id": _block_tool_id(block),
        "permission": dict(permission or {}),
        "meta": meta,
        "block": block,
    }


def pending_deadline(pending: dict[str, Any] | None) -> float:
    if not pending:
        return 0.0
    try:
        return float((pending.get("permission") or {}).get("deadline_ts") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def is_expired(pending: dict[str, Any] | None, now: float | None = None) -> bool:
    deadline = pending_deadline(pending)
    return deadline > 0 and (time.time() if now is None else now) >= deadline


def _format_window(seconds: int) -> str:
    if seconds and seconds % 60 == 0:
        minutes = seconds // 60
        return f"{minutes} 分钟"
    if seconds and seconds > 60:
        return f"{seconds // 60} 分 {seconds % 60} 秒"
    return f"{int(seconds or 0)} 秒"


_NEGATION_PHRASES = (
    "不同意", "不允许", "不可以", "不批准", "不确认", "不要", "不想",
    "不愿意", "不需要", "没有必要", "不必", "不用", "禁止", "取消",
    "拒绝", "无需",
)
_SINGLE_NEGATION_RE = re.compile(
    r"(?:^|[，,。.!！、;；\s])(?:不|别|勿|未)(?:$|[，,。.!！、;；\s])"
)


def _has_negation(prefix: str) -> bool:
    """前缀里是否有拒绝语义（避免把「特别」里的「别」当成否定）。"""
    if any(phrase in prefix for phrase in _NEGATION_PHRASES):
        return True
    if _SINGLE_NEGATION_RE.search(prefix):
        return True
    if prefix.endswith(("不", "勿", "未")):
        return True
    return prefix.endswith("别") and not prefix.endswith("特别")


def _ends_with_affirmed(text: str, label: str) -> bool:
    """label 精确命中，或作为后缀命中且前缀不含否定词。"""
    if text == label:
        return True
    if not text.endswith(label):
        return False
    prefix = text[:-len(label)].rstrip(" ，,。.!！、;；")
    return not _has_negation(prefix)


def is_decision_text(text: str | None) -> bool:
    """文本是否明确命中某个审批 label；未命中的应作为普通消息处理。"""
    stripped = (text or "").strip()
    if not stripped:
        return False
    return any(
        _ends_with_affirmed(stripped, label)
        for label in (ABORT_LABEL, REMEMBER_LABEL, APPROVE_LABEL, REJECT_LABEL)
    )


def decision_from_text(text: str | None) -> str:
    """旧客户端/IM 文本 → 决策；带否定的回复一律视为拒绝。"""
    stripped = (text or "").strip()
    if not stripped:
        return DECISION_DENY
    if _ends_with_affirmed(stripped, ABORT_LABEL):
        return DECISION_ABORT
    if _ends_with_affirmed(stripped, REMEMBER_LABEL):
        return DECISION_REMEMBER
    if _ends_with_affirmed(stripped, APPROVE_LABEL):
        return DECISION_APPROVE
    if _ends_with_affirmed(stripped, REJECT_LABEL):
        return DECISION_DENY
    return DECISION_DENY


def build_other_answer(session, ask_user_tool_use_id: str, content: str) -> str:
    """以用户输入作为 ask_user 的「其他」回复，按卡片 formatAnswers 格式组装（`问题 答案`）。"""
    questions = _questions_of(session, ask_user_tool_use_id)
    if not questions:
        return content
    parts = [f"{q.get('question', '')} {content}" for q in questions if q.get("question")]
    return "\n".join(parts) if parts else content


def format_structured_answers(session, ask_user_tool_use_id: str, answers: list[dict]) -> str:
    """把结构化答案 [{id, selected[], custom}] 还原成模型可读文本（`问题 答案`）。"""
    questions = _questions_of(session, ask_user_tool_use_id)
    if not questions:
        return "\n".join(
            ", ".join([*(a.get("selected") or []), a.get("custom") or ""]).strip(", ")
            for a in answers if isinstance(a, dict)
        ).strip()
    by_id = {str(a.get("id")): a for a in answers if isinstance(a, dict)}
    lines: list[str] = []
    for idx, q in enumerate(questions):
        ans = by_id.get(str(q.get("id") or idx)) or by_id.get(str(idx)) or {}
        selected = [str(s) for s in (ans.get("selected") or [])]
        custom = str(ans.get("custom") or "").strip()
        value = ", ".join([*selected, custom] if custom else selected)
        lines.append(f"{q.get('question', '')} {value}".strip())
    return "\n".join(lines)


def _reply_kind(meta: dict) -> str:
    """占位块对应的回复文件 kind（question / approval / workflow_inputs）。"""
    from core.session.session_format import REPLY_KINDS

    kind = str(meta.get("kind") or "")
    if kind in REPLY_KINDS:
        return kind
    if meta.get(APPROVAL_META_KEY) is not None:
        return "approval"
    if "workflow_inputs" in meta:
        return "workflow_inputs"
    return "question"


def _write_reply_file(
    session,
    tool_use_id: str,
    *,
    kind: str,
    outcome: str,
    text: str,
    settled_at: str,
    extra_meta: dict[str, Any] | None = None,
) -> None:
    """原子写回复 JSON（tool-results/{safe(id)}.json）；失败向上抛异常。"""
    session_dir = getattr(session, "session_dir", None)
    if not session_dir:
        raise OSError("会话目录不可用，无法写入回复文件")
    extra = extra_meta or {}
    permission_outcome = extra.get("permission_outcome")
    workflow_link = extra.get("workflow_link")
    from core.session.session_format import write_reply_json

    write_reply_json(
        session_dir, tool_use_id,
        kind=kind, outcome=outcome, text=text, settled_at=settled_at,
        permission_outcome=permission_outcome if isinstance(permission_outcome, str) else None,
        workflow_link=workflow_link if isinstance(workflow_link, dict) else None,
    )


@_serialized
def settle_placeholder(
    session,
    tool_use_id: str,
    text: str,
    *,
    outcome: str,
    extra_meta: dict[str, Any] | None = None,
) -> bool:
    """把占位 tool_result 结算为最终结果（写回复 JSON + 内存叠加态）。

    写盘顺序：先把占位消息行落盘（若尚未 flush，避免内存改写后落成
    ``ask_user_completed:true`` 的行），再原子写回复 JSON 作为结算提交；
    写失败返回 False、不改内存、保持待答。成功后就地叠加内存块与 tool_use
    块并保存会话状态。
    """
    block = _find_tool_result_block(session, tool_use_id)
    if block is None:
        logger.error(f"[ask-user] 未找到占位符 tool_result: tool_use_id={tool_use_id}")
        return False

    flush = getattr(session, "flush", None)
    if callable(flush):
        try:
            flush()
        except Exception as exc:  # noqa: BLE001 —— 占位行落盘失败只告警
            logger.warning(f"[ask-user] 刷新占位消息失败: {exc}")

    meta = block.setdefault("_meta", {})
    settled_at = now_str()
    kind = _reply_kind(meta)
    try:
        _write_reply_file(
            session, tool_use_id,
            kind=kind, outcome=outcome, text=text, settled_at=settled_at,
            extra_meta=extra_meta,
        )
    except Exception as exc:  # noqa: BLE001 —— 写失败不结算、保持待答
        logger.warning(f"[ask-user] 写入回复文件失败: {exc}")
        return False

    block["content"] = text
    meta.update({
        "ask_user_completed": True,
        "outcome": outcome,
        "settled_at": settled_at,
        **(extra_meta or {}),
    })

    tool_use = _find_tool_use_block(session, tool_use_id)
    if tool_use is not None:
        tu_meta = tool_use.setdefault("_meta", {})
        tu_meta["answered"] = True
        tu_meta["answered_outcome"] = outcome
    else:
        logger.warning(f"[ask-user] 未找到对应的 tool_use/tool_call: id={tool_use_id}")

    # 就地修改了共享消息块（未走 add_message），须置脏否则 save 短路不落盘
    session.mark_dirty()
    session.save()
    return True


def _clear_pending_if_match(permission_store, decision_id: str) -> None:
    """只清与本次结算对应的 pending（单槽并发时避免误清更新的卡）。"""
    if permission_store is None:
        return
    pending = getattr(permission_store, "pending", None)
    if not pending:
        return
    if not decision_id or pending.get("decision_id") == decision_id:
        permission_store.clear_pending()


def _audit_decision(session, permission: dict, decision: str, *, persisted: bool = False,
                    rule_id: str = "", reason: str = "") -> None:
    decision_map = {
        DECISION_APPROVE: "approve",
        DECISION_REMEMBER: "persist" if persisted else "session",
        DECISION_DENY: "reject",
        DECISION_ABORT: "abort",
    }
    append_permission_audit(getattr(session, "session_dir", None), "decided", {
        "source": "user",
        "decision_id": permission.get("decision_id", ""),
        "tool": permission.get("tool", ""),
        "kind": permission.get("kind", "command"),
        **audit_action_fields(permission.get("command", "")),
        "dynamic_kind": permission.get("dynamic_kind", ""),
        "static_prefix": permission.get("static_prefix") or "",
        "decision": decision_map.get(decision, "reject"),
        "persisted": persisted,
        "rule_id": rule_id,
        "reason": reason,
    })


def _expire_pending(
    session,
    pending: dict,
    *,
    source: str,
    permission_store=None,
    audit: bool = True,
) -> bool:
    """结算一张过期审批占位：写 expired 回复、审计与清理单槽 pending。

    回复文件写失败返回 False（保持待答，看门狗下次重试）。
    """
    permission = pending.get("permission") or {}
    tool_use_id = pending.get("tool_use_id") or ""
    timeout = int(permission.get("timeout_seconds") or 0)
    settled = settle_placeholder(
        session, tool_use_id,
        EXPIRED_TEXT.format(window=_format_window(timeout)),
        outcome="expired",
        extra_meta={"permission_outcome": "expired"},
    )
    if not settled:
        return False
    if audit:
        append_permission_audit(getattr(session, "session_dir", None), "expired", {
            "source": source,
            "decision_id": permission.get("decision_id", ""),
            "tool": permission.get("tool", ""),
            "kind": permission.get("kind", "command"),
            **audit_action_fields(permission.get("command", "")),
        })
    _clear_pending_if_match(permission_store, permission.get("decision_id", ""))
    return True


def _apply_permission_side_effects(
    permission: dict,
    decision: str,
    permission_store=None,
    permission_rules=None,
    session=None,
) -> tuple[bool, str, str, list[dict]]:
    """按决策更新会话批准/规则。返回 (persisted, rule_id, reason, saved_rules)。"""
    store = permission_store
    rules = permission_rules
    did = str(permission.get("decision_id", ""))
    command = str(permission.get("command", ""))
    kind = str(permission.get("kind", "command"))

    if decision == DECISION_REMEMBER:
        persisted = False
        rule_id = ""
        reason = ""
        added: list[dict] = []
        scope_key = str(permission.get("scope_key") or "")
        if scope_key:
            # 没有规则类型的动作（MCP 写工具）：记住 = 本会话放行整类动作，
            # 本次调用本身也一并批准（重执行时不再命中 payload 哈希）。
            if store is not None:
                store.approve(scope_key, command, kind=kind)
                store.approve(did, command, kind=kind)
                approve_targets(store, permission)
            return True, "", "本会话放行整类动作", added
        if rules is not None:
            built = build_granted_rule(
                kind=kind, tool=permission.get("tool", "*"), action=command,
                decision="allow",
                suggested=permission.get("suggested_rule"), granted_by="user",
                summary=permission.get("summary", ""), decision_id=did,
            )
            reason = built.reason
            if kind == "mcp" and not built.rule:
                reason = "MCP 操作不支持持久规则，已按会话放行"
            if built.rule:
                for rule in built.rules:
                    saved = rules.add_rule(rule)
                    if saved:
                        added.append(saved)
                if added:
                    persisted = True
                    rule_id = str(added[0].get("id") or "")
                    for extra in implied_path_rules(permission.get("targets") or [],
                                                    "user", did):
                        rules.add_rule(extra)
                    for saved in added:
                        append_permission_audit(getattr(session, "session_dir", None),
                                                "rule_persisted", {
                            "decision_id": did,
                            "rule_id": saved.get("id", ""),
                            "match": saved.get("match", {}),
                            "source": "user",
                        })
                    logger.info(
                        f"[permission] 用户批准并记住（落盘 {len(added)} 条规则）："
                        f"{command[:80]}"
                    )
            if not persisted:
                logger.info(
                    f"[permission] 未生成持久规则（{reason or '规则未落盘'}），"
                    f"仅会话级放行：{command[:80]}"
                )
        if store is not None:
            store.approve(did, command, kind=kind)
            approve_targets(store, permission)
        return persisted, rule_id, reason, added

    if decision == DECISION_APPROVE:
        if store is not None:
            store.approve(did, command, kind=kind)
            # 会话级放行目标：重执行直接通过路径门，无需再判定（设计 §3.4）。
            # 区内危险路径也按目标 decision_id 放行，不能只批越界目标。
            approve_targets(store, permission)
        logger.info(f"[approval] 用户批准高风险命令(本次会话): {command[:80]}")
        return False, "", "", []

    if decision == DECISION_DENY:
        logger.info(f"[approval] 用户拒绝高风险命令: {command[:80]}")
    else:
        logger.info(f"[approval] 用户终止任务（命令未执行）: {command[:80]}")
    return False, "", "", []


def _answer_workflow_form(session, tool_use_id: str, meta: dict,
                          *, text: str | None, inputs: dict | None,
                          clear_secrets: list[str] | None,
                          workspace_uuid: str) -> str:
    """结算工作流运行表单占位：结构化 inputs 直接启动运行，否则按自由文本答复。"""
    if inputs is None:
        ok = settle_placeholder(session, tool_use_id, text or "", outcome="answered")
        return "answered" if ok else OUTCOME_FAILED
    payload = meta.get("workflow_inputs") or {}
    workflow_id = str(payload.get("workflow_id") or "")
    if not workspace_uuid or not workflow_id:
        raise ValueError("工作流运行表单缺少工作区或工作流信息")
    from core.workflows import service as workflow_service
    from core.workflows import store as workflow_store
    from core.workflows.model import (
        format_input_value,
        input_fields,
        merge_form_input_values,
    )
    workflow = workflow_service.get_workflow(workspace_uuid, workflow_id)
    existing = workflow_store.load_secrets(workspace_uuid, workflow_id)
    visible, _merged_secrets, effective = merge_form_input_values(
        workflow, existing, inputs, clear_secrets)
    run_kwargs = {
        "inputs": effective,
        "origin_session_id": str(getattr(session, "session_id", "") or ""),
    }
    if clear_secrets is not None:
        run_kwargs["clear_secrets"] = clear_secrets
    state = workflow_service.run_workflow(
        workspace_uuid, workflow_id, **run_kwargs)
    lines = [
        f"用户已通过运行表单提交参数，工作流「{workflow.name}」已开始运行"
        f"（工作流对话：{state.panel_session_id}）。",
    ]
    for field in input_fields(workflow.inputs):
        value = visible.get(field["key"])
        if value is None or value == "" or value == []:
            continue
        lines.append(f"- {field['label']}：{format_input_value(value)}")
    lines.append("不要再次调用 workflow run；用一句话告知用户已开始运行，完成后会自动通知。")
    extra = {"workflow_link": {
        "workflow_id": workflow_id,
        "workflow_name": workflow.name,
        "session_id": state.panel_session_id,
    }}
    ok = settle_placeholder(session, tool_use_id, "\n".join(lines),
                            outcome="answered", extra_meta=extra)
    return "answered" if ok else OUTCOME_FAILED


def apply_answer(
    session,
    tool_use_id: str,
    *,
    text: str | None = None,
    decision: str | None = None,
    answers: list[dict] | None = None,
    inputs: dict | None = None,
    clear_secrets: list[str] | None = None,
    permission_store=None,
    permission_rules=None,
    workspace_uuid: str = "",
) -> str:
    """结算一次待答占位符。

    返回 ``answered`` / ``aborted`` / ``expired`` / ``not_found``。
    - 审批卡：decision 优先；只有 text 时按 label 映射（未知文本 = 拒绝）。
    - 提问卡：answers 优先，否则用 text。
    - 工作流运行表单：inputs（结构化运行参数）直接启动运行；否则用 text。
    """
    block = _find_tool_result_block(session, tool_use_id)
    if block is None:
        logger.error(f"[ask-user] 未找到占位符 tool_result: tool_use_id={tool_use_id}")
        return "not_found"

    # 已有有效回复文件：拒绝重复提交（即使内存占位块尚未叠加）
    existing_reply = _valid_reply_for(session, tool_use_id)
    if existing_reply is not None:
        logger.info(f"[ask-user] 已有有效回复文件，忽略重复提交: tool_use_id={tool_use_id}")
        return "expired" if existing_reply.get("outcome") == "expired" else "not_found"

    meta = block.get("_meta") or {}
    if not _is_pending_placeholder(meta):
        # 已结算（用户先答、看门狗先结算、或重复提交）：不再改写历史
        logger.info(f"[ask-user] 占位符已结算，忽略重复提交: tool_use_id={tool_use_id}")
        return "expired" if meta.get("outcome") == "expired" else "not_found"
    if meta.get("kind") == "workflow_inputs" or "workflow_inputs" in meta:
        return _answer_workflow_form(
            session, tool_use_id, meta, text=text, inputs=inputs,
            clear_secrets=clear_secrets, workspace_uuid=workspace_uuid,
        )
    permission = meta.get(APPROVAL_META_KEY)
    questions = _questions_of(session, tool_use_id)
    legacy_approval = _is_legacy_approval_card(questions)
    # 类型以卡片自身为准，与 classify_pending 同一优先级：单槽 pending 残留时提问卡
    # 不能被判成审批，否则用户答案会被当成「未知文本＝拒绝」直接吃掉。
    hint = classify_pending(session, permission_store)
    is_approval = (
        meta.get("kind") == "approval"
        or permission is not None
        or legacy_approval
        or (hint is not None and hint[0] == "approval" and hint[1] == tool_use_id)
    )
    # 旧卡片缺失载荷（升级前发出、重启后 pending 已丢）：退化为自由文本答复，
    # 不做任何批准/落盘副作用（fail closed）。即使 store 里还有单槽 pending，
    # 也无法确认它属于这张卡，不能把 A 卡的决定施加到 B 命令。
    if is_approval and not permission:
        is_approval = False

    if is_approval:
        # 卡片自带载荷时只按它自己的 decision_id 结算；不要回退到单槽 pending——
        # 那是另一张卡的命令。缺失载荷的旧卡片在上方已降级为自由文本。
        permission = dict(permission or {})
        pending = {"tool_use_id": tool_use_id, "permission": permission, "meta": meta,
                   "block": block}
        if decision is None:
            decision = decision_from_text(text)
        if decision not in DECISIONS:
            decision = DECISION_DENY

        if is_expired(pending):
            ok = _expire_pending(
                session, pending, source="user", permission_store=permission_store,
            )
            return "expired" if ok else OUTCOME_FAILED

        persisted, rule_id, reason, saved_rules = _apply_permission_side_effects(
            permission, decision, permission_store, permission_rules, session=session)
        _audit_decision(session, permission, decision, persisted=persisted,
                        rule_id=rule_id, reason=reason)
        _clear_pending_if_match(permission_store, permission.get("decision_id", ""))

        if decision == DECISION_APPROVE:
            ok = settle_placeholder(session, tool_use_id, APPROVE_TEXT, outcome="approved",
                                    extra_meta={"permission_outcome": "approved"})
            return "answered" if ok else OUTCOME_FAILED
        if decision == DECISION_REMEMBER:
            if persisted and permission.get("scope_key"):
                remember_text = "用户已允许本会话内该类操作（含其它参数），未写入持久规则。可以继续执行。"
            elif persisted:
                rule_info = []
                for rule in (saved_rules or []):
                    label = mask_secrets(str(rule.get("display") or "")).strip()
                    if not label:
                        continue
                    rid = str(rule.get("id") or "").strip()
                    mtype = str((rule.get("match") or {}).get("type") or "").strip()
                    meta = "，".join(x for x in (rid, mtype) if x)
                    rule_info.append(f"{label}（{meta}）" if meta else label)
                remember_text = REMEMBER_TEXT
                if rule_info:
                    remember_text += (
                        f"\n\n（系统提示：已保存的规则：{'；'.join(rule_info)}。"
                        "只有匹配这些规则的操作会自动放行，其他操作仍需确认。）"
                    )
            else:
                remember_text = APPROVE_TEXT + "\n\n（系统提示：该操作无法生成持久规则，仅本次会话放行。）"
            ok = settle_placeholder(session, tool_use_id, remember_text, outcome="remembered",
                                    extra_meta={"permission_outcome": "remembered"})
            return "answered" if ok else OUTCOME_FAILED
        if decision == DECISION_ABORT:
            ok = settle_placeholder(session, tool_use_id, ABORT_TEXT, outcome="aborted",
                                    extra_meta={"permission_outcome": "aborted"})
            return "aborted" if ok else OUTCOME_FAILED
        ok = settle_placeholder(session, tool_use_id, DENY_TEXT, outcome="denied",
                                extra_meta={"permission_outcome": "denied"})
        return "answered" if ok else OUTCOME_FAILED

    # 提问卡：结构化答案优先，否则自由文本
    answer_text = text or ""
    if answers is not None:
        answer_text = format_structured_answers(session, tool_use_id, answers)
    ok = settle_placeholder(session, tool_use_id, answer_text, outcome="answered")
    return "answered" if ok else OUTCOME_FAILED


def inject_ask_user_answer(session, ask_user_tool_use_id: str, answer: str,
                           permission_store=None, permission_rules=None) -> bool:
    """兼容入口：把用户答案注入占位 tool_result 并标记 answered，返回是否找到占位符。

    审批卡走结构化决策（文本按 label 映射）；提问卡保持自由文本语义。
    """
    logger.info(f"[ask-user] 注入答案: tool_use_id={ask_user_tool_use_id}")
    outcome = apply_answer(
        session, ask_user_tool_use_id, text=answer,
        permission_store=permission_store, permission_rules=permission_rules,
    )
    return outcome not in ("not_found", "failed")


def settle_expired_approvals(
    session,
    *,
    permission_store=None,
    now: float | None = None,
    audit: bool = True,
) -> list[str]:
    """结算会话内所有已过期的审批占位（只结算，不恢复）。返回 tool_use_id 列表。"""
    settled: list[str] = []
    for _msg, block in _iter_tool_result_blocks(session):
        meta = block.get("_meta") or {}
        if not _is_pending_placeholder(meta):
            continue
        if _valid_reply_for(session, _block_tool_id(block)) is not None:
            continue
        permission = meta.get(APPROVAL_META_KEY)
        if meta.get("kind") != "approval" and not permission:
            continue
        tool_use_id = _block_tool_id(block)
        pending = {
            "tool_use_id": tool_use_id,
            "permission": dict(permission or {}),
            "meta": meta,
            "block": block,
        }
        if not is_expired(pending, now=now):
            continue
        _expire_pending(
            session, pending, source="watchdog",
            permission_store=permission_store, audit=audit,
        )
        settled.append(tool_use_id)
    return settled
