"""输入框推荐输入（suggest）生成服务。

单路线：确保 runner（真实会话，下一轮对话直接复用它）→ 复制上一次主请求的
system/tools（没有就按 runner 同一装配现算）→ 复用 ``_prepare_messages_for_llm``
组装消息 + 末尾追加一条合成 user 消息 → 单次 ``chat()`` → 解析过滤 → 丢弃。

不做自建上下文、不做尾部截断；不写会话、不执行工具、不 claim 运行权。
设计见 workspace/default/cili-input-suggest-plan-2026-11-13.md §3.2 / §4。
"""

from __future__ import annotations

import logging

from core.compression import count_tokens_approx
from core.kernel.turn_context import as_turn_context
from core.llm.client import _extract_json_dict
from core.llm.types import Message, TextBlock, ToolCallBlock, ToolResultBlock
from core.session import baseline
from core.usage import format_usage_summary

logger = logging.getLogger(__name__)

_MAX_ITEMS = 4
_MIN_ITEMS = 2
_MAX_ITEM_CHARS = 90
# 草稿改写只出一条，长度由模型决定（用户想美化一整句输入）
_MAX_DRAFT_INPUT_CHARS = 500
_MIN_ITEM_CHARS = 4

# 模型若仍调用工具时的拒绝文案（轻量版 deny 回调）
_DENY_TEXT = "工具在建议生成中不可用。请直接输出 JSON 建议，不要调用任何工具。"
_STRICT_REMINDER = '请严格只输出 JSON：{"suggestions": ["..."]}，不要输出任何其他文字。'

# 申请者的「助手口吻」前缀：这些不是用户会输的话
_ASSISTANT_PREFIXES = (
    "让我", "我会", "我来", "我可以", "我先",
    "好的，我", "好的，让我", "正在", "已经",
)
# 纯评价语（整句匹配才丢，避免误伤「好的，继续」）
_EVALUATIVE_EXACT = {"谢谢", "多谢", "好的", "明白了", "收到", "很棒", "太棒了"}

# 空会话生成失败时的静态兜底（source=fallback）
_STATIC_FALLBACK = [
    "帮我了解这个工作区有什么",
    "根据项目说明给我一些上手建议",
    "列出现有文件并总结",
]


class SuggestError(Exception):
    """建议生成失败（路由层转 503）。"""


# ─── 工作流上下文（工作流面板会话）──────────────────────────────────


def _workflow_context(runner) -> dict | None:
    """读取当前会话绑定的工作流定义与运行状态；非工作流会话返回 None。"""
    meta = getattr(getattr(runner, "session", None), "metadata", None)
    if not isinstance(meta, dict):
        return None
    panel = meta.get("workflow_panel")
    if not isinstance(panel, dict) or not panel.get("workflow_id"):
        return None
    workflow_id = str(panel["workflow_id"])
    try:
        from core.workflows import store
        workspace_uuid = getattr(runner, "workspace_uuid", "") or ""
        workflow = store.load_workflow(workspace_uuid, workflow_id, warn=False)
        if workflow is None:
            return None
        state = store.load_state(workspace_uuid, workflow_id)
    except Exception:  # noqa: BLE001 —— 建议生成不因上下文读取失败而中断
        logger.debug("[suggest] 读取工作流上下文失败", exc_info=True)
        return None
    return {"workflow": workflow, "state": state}


def _workflow_fallback(ctx: dict) -> list[str]:
    """工作流会话的确定性兜底建议（LLM 生成失败时使用）。"""
    workflow = ctx["workflow"]
    items: list[str] = []
    if not workflow.steps:
        items += ["描述这个工作流要解决的问题", "把目标拆成 3–5 个步骤",
                  "说明每一步的输入和产物"]
    else:
        items.append("运行当前工作流")
        first = workflow.steps[0].name
        items.append(f"修改第 1 步：{first}"[:_MAX_ITEM_CHARS])
        items.append("增加一个汇总步骤")
    return items[:_MAX_ITEMS]


# ─── 入口 ────────────────────────────────────────────────────────────


def generate_suggestions(runner, refresh: bool = False,
                         exclude: list[str] | None = None,
                         user_input: str = "") -> dict:
    """生成 3–4 条推荐输入。

    Args:
        runner: 会话的真实 SessionRunner（路由层经 ``_get_or_create_runner`` 获取，
            下一轮对话复用同一个）
        refresh: 换一批标记（本方案无结果缓存，仅透传记录）
        exclude: 上一批建议，用于换一批时去重
        user_input: 输入框里已有的草稿；非空时生成「改写/美化草稿」的建议

    Returns:
        {"suggestions": [...], "source": "context"|"cold_start"|"fallback",
         "route": "prefixed"|"fresh"}
    """
    if runner is None or getattr(runner, "client", None) is None:
        raise SuggestError("会话尚未就绪，请稍后再试")

    draft = str(user_input or "").strip()[:_MAX_DRAFT_INPUT_CHARS]
    empty = _is_empty_session(runner)
    workflow_ctx = _workflow_context(runner)
    route = "fresh"
    try:
        system, tools, session_id, route, record = _select_prefix(runner)
        items = _request_suggestions(
            runner, system, tools, session_id, record=record,
            is_empty=empty, exclude=exclude, route=route, draft=draft,
            workflow_ctx=workflow_ctx,
        )
    except SuggestError:
        if workflow_ctx is not None:
            return {"suggestions": _workflow_fallback(workflow_ctx),
                    "source": "fallback", "route": route}
        if empty:
            logger.warning("[suggest] 空会话生成失败，使用静态兜底")
            return {"suggestions": list(_STATIC_FALLBACK),
                    "source": "fallback", "route": route}
        raise
    except Exception as e:  # noqa: BLE001 —— 统一转成可读失败语义
        logger.warning("[suggest] 生成失败: %s", e)
        if workflow_ctx is not None:
            return {"suggestions": _workflow_fallback(workflow_ctx),
                    "source": "fallback", "route": route}
        if empty:
            return {"suggestions": list(_STATIC_FALLBACK),
                    "source": "fallback", "route": route}
        raise SuggestError("生成建议失败，请稍后再试") from e

    return {
        "suggestions": items,
        "source": "cold_start" if empty else "context",
        "route": route,
    }


# ─── 前缀选择（最后基线优先，否则现算） ─────────────────────────────────


def _record_request_matches(runner, record: dict) -> bool:
    """基线的请求身份（model/base_url）与当前 client 一致；interface 只作审计。"""
    client = getattr(runner, "client", None)
    req = record.get("request") if isinstance(record, dict) else None
    if client is None or not isinstance(req, dict):
        return False
    return (
        str(req.get("model") or "") == str(getattr(client, "model_name", "") or "")
        and (req.get("base_url") or "") == str(getattr(client, "base_url", "") or "")
    )


def _prefix_from_record(record: dict) -> tuple[list, list]:
    """从基线记录取 system/tools（统一归一化，保证与 breakdown 同源）。"""
    state = baseline.normalize_state(record.get("state"))
    return state["system"], state["tools"]


def _select_prefix(runner) -> tuple:
    """返回 (system, tools, session_id, route, record)。

    prefixed：最后一条基线记录的 system/tools（model/base_url 与当前 client 匹配）
    原样复用（逐字节保真，吃缓存）；不比较当前 turn interface。
    fresh：临时切 web 接口后只读采集当前状态（不写盘），返回临时 record。
    """
    session_id = getattr(runner, "master_session_id", "") or ""
    last_fn = getattr(runner, "last_baseline_for_aux", None)
    rec = None
    if callable(last_fn):
        try:
            rec = last_fn()
        except Exception:  # noqa: BLE001
            rec = None
    else:
        aux_fn = getattr(runner, "baseline_for_aux", None)
        if callable(aux_fn):
            try:
                candidate = aux_fn()
            except Exception:  # noqa: BLE001
                candidate = None
            if baseline.is_valid_record(candidate) and _record_request_matches(runner, candidate):
                rec = candidate
    if baseline.is_valid_record(rec) and _record_request_matches(runner, rec):
        system, tools = _prefix_from_record(rec)
        return system, tools, session_id, "prefixed", rec

    # 测试替身鸭子回退：旧 _last_request_prefix 含 system/tools 且身份匹配
    prefix = getattr(runner, "_last_request_prefix", None)
    client = getattr(runner, "client", None)
    if isinstance(prefix, dict) and client is not None:
        model_ok = prefix.get("model") == getattr(client, "model_name", "")
        base_ok = (prefix.get("base_url") or "") == (getattr(client, "base_url", "") or "")
        if model_ok and base_ok and prefix.get("system") and isinstance(prefix.get("tools"), list):
            state = baseline.normalize_state({
                "system": prefix["system"],
                "tools": prefix["tools"],
                "user_blocks": [],
            })
            rec = baseline.make_record(state, {
                "model": prefix.get("model") or "",
                "base_url": prefix.get("base_url") or "",
            })
            return (state["system"], state["tools"],
                    prefix.get("session_id") or session_id, "prefixed", rec)

    rec = _render_fresh_record(runner)
    system, tools = _prefix_from_record(rec)
    return system, tools, session_id, "fresh", rec


def _render_fresh_record(runner) -> dict:
    """按 runner 自己的装配现算基线记录（不写盘、不改内存 last）。

    回合结束后路由会 ``set_turn_interface(None)``，接口专属工具与 interface_caps
    段会变；这里临时切到 web（本端点仅 Web 调用）后立刻恢复，尽量与上一回合同形。
    runner 运行中不 mutate——宁可缓存 miss，也不破坏进行中的回合。
    """
    prev = getattr(runner, "_turn_interface", None)
    mutated = False
    if not getattr(runner, "_running", False) and prev != "web":
        try:
            runner.set_turn_interface("web")
            mutated = True
        except Exception:  # noqa: BLE001
            logger.debug("[suggest] set_turn_interface('web') 失败", exc_info=True)
    try:
        collect = getattr(runner, "ephemeral_baseline_record", None)
        if callable(collect):
            try:
                rec = collect()
            except Exception:  # noqa: BLE001
                rec = None
            if baseline.is_valid_record(rec):
                return rec
        system = as_turn_context(runner).build_system_prompt()
        tools = list(getattr(runner, "tool_schemas", []) or [])
        state = baseline.normalize_state(
            {"system": system, "tools": tools, "user_blocks": []}
        )
        return baseline.make_record(state, {})
    finally:
        if mutated:
            try:
                runner.set_turn_interface(prev)
            except Exception:  # noqa: BLE001
                logger.debug("[suggest] 恢复 turn_interface 失败", exc_info=True)


# ─── 单次调用 ─────────────────────────────────────────────────────────


def _request_suggestions(runner, system, tools, session_id, *, record: dict,
                         is_empty: bool,
                         exclude: list[str] | None, route: str,
                         draft: str = "", workflow_ctx: dict | None = None) -> list[str]:
    messages = list(as_turn_context(runner).prepare_messages_for_llm(
        pad_dangling=False, include_baseline=True, record=record,
    ))
    if route == "fresh":
        _guard_context_size(runner, messages, record)
        _guard_dangling_tool_use(messages)
    _append_instruction(messages, _instruction(is_empty, exclude, draft, workflow_ctx))

    client = runner.client
    response = client.chat(
        messages=messages,
        system=system,
        tools=tools,
        session_id=session_id,
    )
    _log_usage(route, response, client)

    items, response = _parse_or_retry(
        client, messages, response, system, tools, session_id, route,
    )

    # 草稿改写：只要一条，不做长度过滤（长度交给模型）
    need = 1 if draft else _MIN_ITEMS
    filtered = _filter_items(items, exclude, limit=1 if draft else _MAX_ITEMS,
                             max_chars=None if draft else _MAX_ITEM_CHARS,
                             rewrite=bool(draft))
    if len(filtered) < need and exclude:
        # 换一批时模型常给出与上一批几乎相同的建议，被 exclude 全数滤掉；
        # 带着明确的负例再要一次（硬上限一轮）
        filtered = _refresh_retry(
            client, messages, response, system, tools, session_id, route,
            exclude, limit=1 if draft else _MAX_ITEMS,
            max_chars=None if draft else _MAX_ITEM_CHARS, rewrite=bool(draft),
        )
    if len(filtered) < need:
        logger.info("[suggest] 条数不足：raw=%r exclude=%r", items, exclude)
        raise SuggestError("没有更多新建议，请稍后再试")
    return filtered


def _parse_or_retry(client, messages, response, system, tools, session_id, route):
    """解析建议；失败时补一轮（deny 工具 / 严格 JSON），返回 (items, 最后一次响应)。"""
    items = _parse_items(response)
    if items is not None:
        return items, response
    tool_calls = [b for b in response.content if isinstance(b, ToolCallBlock)]
    if tool_calls:
        followup = [Message(role="assistant", content=response.content),
                    Message(role="user", content=[
                        ToolResultBlock(tool_use_id=b.id, content=_DENY_TEXT, is_error=True)
                        for b in tool_calls
                    ])]
        error_msg = "模型持续请求工具，未产出建议"
    else:
        followup = [Message(role="assistant", content=response.content),
                    Message(role="user", content=[TextBlock(text=_STRICT_REMINDER)])]
        error_msg = "解析建议失败"

    response = client.chat(
        messages=messages + followup,
        system=system,
        tools=tools,
        session_id=session_id,
    )
    _log_usage(route + "+retry", response, client)
    items = _parse_items(response)
    if items is None:
        raise SuggestError(error_msg)
    return items, response


def _refresh_retry(client, messages, response, system, tools, session_id,
                   route, exclude, limit=_MAX_ITEMS, max_chars=_MAX_ITEM_CHARS,
                   rewrite=False):
    """换一批时若新建议全被去重，带负例再要一轮；返回过滤后的结果（可能仍不足）。"""
    previous = "；".join(f"“{x}”" for x in exclude[:4])
    count = "1 条新的改写" if limit == 1 else "3–4 条新建议"
    reminder = (
        f"你给出的建议与上一批重复（{previous}）。请换完全不同的方向和说法，"
        f"输出{count}，不要与上一批相同或近义。"
        '只输出 JSON：{"suggestions": ["..."]}，不要输出任何其他文字。'
    )
    followup = [Message(role="assistant", content=response.content),
                Message(role="user", content=[TextBlock(text=reminder)])]
    response = client.chat(
        messages=messages + followup,
        system=system,
        tools=tools,
        session_id=session_id,
    )
    _log_usage(route + "+refresh", response, client)
    items = _parse_items(response)
    return _filter_items(items or [], exclude, limit=limit, max_chars=max_chars,
                         rewrite=rewrite)


def _append_instruction(messages: list[Message], text: str) -> None:
    """在消息副本末尾放合成指令，保证角色交替。

    正常回合收尾最后一条是 assistant → 直接追加（保持与下一回合主请求的断点对齐）。
    空会话的 prepared 消息只有一条注入的 user（project_instructions）→ 合并进该条，避免连续
    同角色消息（OpenAI/Bedrock 约束）。
    """
    blocks = [TextBlock(text=text)]
    if messages and messages[-1].role == "user":
        last = messages[-1]
        content = last.content
        if isinstance(content, str):
            merged = [TextBlock(text=content)] + blocks
        else:
            merged = list(content) + blocks
        messages[-1] = Message(role="user", content=merged)
    else:
        messages.append(Message(role="user", content=blocks))


def _log_usage(route: str, response, client) -> None:
    usage = getattr(response, "usage", None)
    if usage is None:
        return
    protocol = getattr(getattr(client, "config", None), "protocol", "") or ""
    logger.info("[suggest] route=%s %s", route,
                format_usage_summary(usage.to_dict(), protocol))


def _instruction(is_empty: bool, exclude: list[str] | None = None,
                 draft: str = "", workflow_ctx: dict | None = None) -> str:
    if draft:
        lines = [
            "[SUGGESTION MODE]",
            "你是这个编码会话的助手本身。用户在输入框里已经有草稿，"
            "请把这条草稿改写成一个更好、可直接发送的版本："
            "更具体、更明确、保留原意。",
            f"用户草稿：{draft}",
            "要求：中文；只输出 1 条；长度按内容需要决定，不要为了简短而丢信息；"
            "不要复述已完成的内容；不要提问；不要评价；不要调用任何工具。",
        ]
    else:
        lines = [
            "[SUGGESTION MODE]",
            "你是这个编码会话的助手本身。请推测用户接下来最可能输入什么，"
            "给出 3–4 条可直接发送的候选消息。",
            "要求：中文；口语化、具体；每条 15–60 字，写成一句完整的话"
            "（带上要做的事和对象，不要只说「继续」这类空话）；覆盖不同意图"
            "（继续推进 / 追问细节 / 换个方向）；不要复述已完成的内容；"
            "不要提问；不要评价；不要调用任何工具。",
        ]
    if workflow_ctx is not None:
        wf = workflow_ctx["workflow"]
        st = workflow_ctx["state"]
        steps = []
        for index, step in enumerate(wf.steps, 1):
            item = st.items.get(step.id)
            steps.append(f"{index}.{step.name}（{item.status if item else 'pending'}）")
        lines.append(
            f"当前是工作流「{wf.name}」的对话（编辑与运行共用；运行状态：{st.status}）。"
            + ("步骤：" + "；".join(steps) if steps else "")
        )
        if not wf.steps:
            lines.append(
                "这是空的工作流草稿：建议围绕描述目标、拆分 3–5 个步骤、"
                "写明每一步的输入与产物；不要建议运行。"
            )
        else:
            lines.append(
                "建议围绕维护当前工作流：调整某步要求或执行器、增删步骤、"
                "修改运行输入项、运行工作流或只重跑某步（run_step）。"
            )
    if exclude:
        previous = "；".join(f"“{x}”" for x in exclude[:4])
        lines.append(
            f"上一批建议：{previous}。请务必换不同的角度和说法，"
            "不要与它们相同或近义。"
        )
    if is_empty and not draft and workflow_ctx is None:
        lines.append("这是新会话，还没有任何对话，请给出冷启动建议。")
    lines.append('只输出 JSON：{"suggestions": ["..."]}，不要输出任何其他文字。')
    return "\n".join(lines)


# ─── 解析 / 过滤 ──────────────────────────────────────────────────────


def _parse_items(response) -> list[str] | None:
    texts = [b.text for b in response.content
             if isinstance(b, TextBlock) and b.text]
    if not texts:
        return None
    data = _extract_json_dict("\n".join(texts))
    if not isinstance(data, dict):
        return None
    raw = data.get("suggestions")
    if not isinstance(raw, list):
        return None
    items = [str(x).strip() for x in raw if str(x).strip()]
    return items or None


def _filter_items(items: list[str], exclude: list[str] | None,
                  limit: int = _MAX_ITEMS, max_chars: int | None = _MAX_ITEM_CHARS,
                  rewrite: bool = False) -> list[str]:
    """输出后置过滤（代码层，不只靠 prompt）。

    max_chars=None 表示不限长度；rewrite=True（草稿改写）只保留最小字数与
    问句/空话检查，长度和句式交给模型。
    """
    excluded = {_norm_key(x) for x in (exclude or []) if isinstance(x, str)}
    result: list[str] = []
    seen: set[str] = set()
    for raw in items:
        text = " ".join(str(raw).split())
        if len(text) < _MIN_ITEM_CHARS or (max_chars is not None and len(text) > max_chars):
            continue
        if not rewrite and ("？" in text or "?" in text):
            continue  # 草稿改写保留原草稿的问句形态
        if any(text.startswith(p) for p in _ASSISTANT_PREFIXES):
            continue
        if text.rstrip("。！!") in _EVALUATIVE_EXACT:
            continue
        if not rewrite:
            # 单句：句号/感叹号只允许出现在末尾，分号一律拒绝
            if "；" in text or "\n" in text:
                continue
            if "。" in text[:-1] or "！" in text[:-1] or "!" in text[:-1]:
                continue
        key = _norm_key(text)
        if key in excluded or key in seen:
            continue
        seen.add(key)
        result.append(text)
        if len(result) >= limit:
            break
    return result


def _norm_key(text: str) -> str:
    return "".join(str(text).split()).rstrip("。！!？?").lower()


# ─── 上下文规模 / 空会话判定 ───────────────────────────────────────────


def _guard_context_size(runner, messages: list[Message],
                        record: dict | None = None) -> None:
    """fresh 路径下请求可能远超上下文（历史会话未压缩）。超限直接失败，不裁剪。

    overhead 只加基线 system + tools（user_blocks 已注入 messages 内，不双计）。
    """
    max_ctx = int(getattr(getattr(runner, "model", None),
                          "max_context_tokens", 320000) or 320000)
    estimate = 0
    for msg in messages:
        content = msg.content
        if isinstance(content, str):
            estimate += count_tokens_approx(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, TextBlock):
                    estimate += count_tokens_approx(block.text)
    if baseline.is_valid_record(record):
        info = baseline.overhead_breakdown(record["state"])
        estimate += int(info["system_prompt_tokens"]) + int(info["tool_schema_tokens"])
    if estimate > max_ctx * 0.9:
        raise SuggestError("会话过长，请先发送一条消息后重试")


def _guard_dangling_tool_use(messages: list[Message]) -> None:
    """fresh 路径若存在未配对的 tool_use（崩溃/中断残留），请求会被 API 拒绝。

    不在建议生成里补占位（会写会话），直接提示用户先发一条消息让主循环修复。
    """
    pending: set[str] = set()
    for msg in messages:
        content = msg.content
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, ToolCallBlock):
                pending.add(block.id)
            elif isinstance(block, ToolResultBlock):
                pending.discard(block.tool_use_id)
    if pending:
        raise SuggestError("会话状态不完整，请先发送一条消息后重试")


def _is_empty_session(runner) -> bool:
    """会话是否为空（没有任何进入 LLM 上下文的消息）。"""
    try:
        from core.session_runner_runtime.conversation import ConversationStore

        messages = getattr(getattr(runner, "session", None), "messages", None) or []
        return not any(ConversationStore.is_message_in_context(m) for m in messages)
    except Exception:  # noqa: BLE001
        return False
