"""会话统一基线：baseline.jsonl 记录读写、状态比较、请求视图与开销估算。

设计见 ``workspaces/default/docs/design/tool-deferral-and-mcp-on-demand-plan-2026-12-23.md``
（统一基线模型 / 请求生命周期 / 压缩与 token 口径）。

- 基线快照是会话当前状态的投影：``{system, tools, user_blocks}``，每次变化追加一条
  完整记录到 ``{session_dir}/baseline.jsonl``；读取取最后一条有效记录。
- ``messages.jsonl`` 保持纯对话消息；旧格式（首条 user 注入块 / diff 消息 / 旧摘要前缀）
  只在请求/摘要视图中过滤，不改写原文件。
- ``user_blocks`` 只在请求视图虚拟注入首条可锚定 user 之前，不写入消息历史。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
from pathlib import Path
from typing import Any

from core.compression import count_tokens_approx
from core.time_utils import now_str

logger = logging.getLogger(__name__)

BASELINE_TYPE = "baseline"
BASELINE_VERSION = 1
STATE_KEYS = ("system", "tools", "user_blocks")

# 旧格式（dynamic_context 机制）写入过的基线元数据键：过滤副本时删除，
# 仅用于读取旧 jsonl。
OLD_BASELINE_META_KEYS = (
    "dynamic_context",
    "dynamic_kind",
    "injected_blocks",
    "user_layer_blocks",
    "real_input_block",
    "summary_block",
)


# ─── 状态与记录 ──────────────────────────────────────────────────────


def normalize_state(raw: Any) -> dict:
    """补齐三项基线字段并校验类型；未知顶层字段丢弃。"""
    raw = raw if isinstance(raw, dict) else {}
    system = raw.get("system")
    if isinstance(system, str):
        system = [system]
    if not isinstance(system, list):
        system = []
    tools = raw.get("tools")
    if not isinstance(tools, list):
        tools = []
    user_blocks = raw.get("user_blocks")
    if not isinstance(user_blocks, list):
        user_blocks = []
    return {
        "system": [x for x in system if isinstance(x, str)],
        "tools": [dict(t) for t in tools if isinstance(t, dict)],
        "user_blocks": [
            {"kind": str(b.get("kind") or ""), "text": str(b.get("text") or "")}
            for b in user_blocks
            if isinstance(b, dict)
        ],
    }


def is_valid_record(record: Any) -> bool:
    """鸭子校验：dict 且 ``state`` 含合法三字段（防 MagicMock 自动属性被当记录）。"""
    if not isinstance(record, dict):
        return False
    state = record.get("state")
    if not isinstance(state, dict):
        return False
    system = state.get("system")
    if not (isinstance(system, str) or isinstance(system, list)):
        return False
    if not isinstance(state.get("tools"), list):
        return False
    if not isinstance(state.get("user_blocks"), list):
        return False
    return True


def normalize_record(record: dict) -> dict:
    """把（可能是测试替身合成的）记录归一化为标准形态。

    ``after_message_id`` 可选：存在时保留（非字符串/空串归一为 None）；
    旧记录无该字段保持缺失（按最新处理）；旧 ``after_seq`` 忽略。
    """
    state = normalize_state(record.get("state"))
    req = record.get("request") if isinstance(record.get("request"), dict) else {}
    rec = {
        "type": record.get("type") or BASELINE_TYPE,
        "version": record.get("version") or BASELINE_VERSION,
        "id": str(record.get("id") or ""),
        "timestamp": str(record.get("timestamp") or ""),
        "request": normalize_request(req),
        "state": state,
    }
    if "after_message_id" in record:
        value = record.get("after_message_id")
        rec["after_message_id"] = value if isinstance(value, str) and value else None
    return rec


def normalize_request(request: Any) -> dict:
    """规范化请求身份与模型配置参数（旧记录缺字段补空串/0，未知字段丢弃）。"""
    request = request if isinstance(request, dict) else {}

    def _text(key: str) -> str:
        value = request.get(key)
        return str(value or "") if value is not None else ""

    def _int(key: str) -> int:
        value = request.get(key)
        if isinstance(value, bool) or value is None or value == "":
            return 0
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    return {
        "model": _text("model"),
        "base_url": _text("base_url"),
        "interface": _text("interface"),
        "model_ref": _text("model_ref"),
        "protocol": _text("protocol"),
        "reasoning": _text("reasoning"),
        "model_type": _text("model_type"),
        "max_output_tokens": _int("max_output_tokens"),
        "max_context_tokens": _int("max_context_tokens"),
        "cache_control": _text("cache_control"),
    }


def canonical_state(state: Any) -> str:
    """规范化序列化：列表保持原顺序，dict 键排序；用于状态比较/指纹。"""
    s = normalize_state(state)
    return json.dumps(
        {"system": s["system"], "tools": s["tools"], "user_blocks": s["user_blocks"]},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def state_fingerprint(state: Any) -> str:
    """状态规范化 hash（用于 usage 锚点指纹）。"""
    return hashlib.sha256(canonical_state(state).encode("utf-8")).hexdigest()


def make_record(state: Any, request: Any, *, id: str | None = None,
                timestamp: str | None = None,
                after_message_id: str | None = None) -> dict:
    """生成一条完整 baseline 记录（含对齐字段 after_message_id）。"""
    return {
        "type": BASELINE_TYPE,
        "version": BASELINE_VERSION,
        "id": id or f"bl_{secrets.token_hex(4)}",
        "timestamp": timestamp or now_str(),
        "request": normalize_request(request),
        "state": normalize_state(state),
        "after_message_id": (
            after_message_id if isinstance(after_message_id, str) and after_message_id else None
        ),
    }


def record_changed(last: Any, state: Any, request: Any) -> bool:
    """最后记录与当前状态/请求身份不同（或没有最后记录）。"""
    if not isinstance(last, dict):
        return True
    if canonical_state(state) != canonical_state(last.get("state")):
        return True
    return normalize_request(request) != normalize_request(last.get("request"))


def parse_record(line: Any) -> dict | None:
    """校验并解析一行 baseline 记录；损坏/非法返回 None。"""
    try:
        data = json.loads(line) if isinstance(line, str) else line
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("type") != BASELINE_TYPE:
        return None
    if data.get("version") != BASELINE_VERSION:
        return None
    state = data.get("state")
    if not isinstance(state, dict):
        return None
    if not (isinstance(state.get("system"), list)
            and isinstance(state.get("tools"), list)
            and isinstance(state.get("user_blocks"), list)):
        return None
    rec = normalize_record(data)
    if not rec["id"]:
        rec["id"] = f"bl_{secrets.token_hex(4)}"
    return rec


# ─── 读写 ────────────────────────────────────────────────────────────


def read_last_valid_record(path: Path | str) -> dict | None:
    """从文件尾部扫描，返回最后一条有效记录；缺失/空/全损坏返回 None。"""
    path = Path(path)
    if not path.exists():
        return None
    try:
        raw_lines = path.read_bytes().splitlines()
    except OSError as e:
        logger.warning(f"[baseline] 读取失败 {path}: {e}")
        return None
    for raw in reversed(raw_lines):
        try:
            text = raw.decode("utf-8-sig").strip()
        except UnicodeDecodeError:
            continue
        if not text:
            continue
        rec = parse_record(text)
        if rec is not None:
            return rec
    return None


def append_record(path: Path | str, record: dict) -> None:
    """追加一行完整快照并 flush+fsync。调用方负责持有会话锁。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


# ─── 状态派生 ────────────────────────────────────────────────────────


def active_names_from_state(state: Any) -> list[str]:
    """从 state.tools 取工具名（保持序、去重）。"""
    names: list[str] = []
    seen: set[str] = set()
    tools = state.get("tools") if isinstance(state, dict) else None
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if isinstance(name, str) and name and name not in seen:
            seen.add(name)
            names.append(name)
    return names


def overhead_breakdown(state: Any) -> dict:
    """基线开销估算：system + tools schema + user_blocks。"""
    s = normalize_state(state)
    system_tokens = count_tokens_approx("\n".join(s["system"]))
    tool_tokens = (
        count_tokens_approx(json.dumps(s["tools"], ensure_ascii=False))
        if s["tools"] else 0
    )
    block_text = "\n".join(b["text"] for b in s["user_blocks"] if b.get("text"))
    block_tokens = count_tokens_approx(block_text) if block_text else 0
    return {
        "system_prompt_tokens": system_tokens,
        "tool_schema_tokens": tool_tokens,
        "baseline_context_tokens": block_tokens,
        "overhead_tokens": system_tokens + tool_tokens + block_tokens,
    }


# ─── 旧格式过滤与请求视图 ─────────────────────────────────────────────


def _injected_indices(meta: dict) -> list[int]:
    """旧注入块下标：injected_blocks ∪ user_layer_blocks（合法整数去重）。"""
    raw: list = []
    for key in ("injected_blocks", "user_layer_blocks"):
        value = meta.get(key)
        if isinstance(value, (list, tuple)):
            raw.extend(value)
    return sorted({
        i for i in raw
        if isinstance(i, int) and not isinstance(i, bool)
    })


def _filter_one(msg: dict) -> dict | None:
    """单条消息的旧格式过滤；返回副本或 None（丢弃）。"""
    if not isinstance(msg, dict):
        return msg
    meta = msg.get("meta") or {}
    if meta.get("dynamic_context"):
        return None  # 旧 diff / 环境 baseline system 消息等
    new_meta = {k: v for k, v in meta.items() if k not in OLD_BASELINE_META_KEYS}
    new_msg = dict(msg)
    new_msg["meta"] = new_meta
    content = msg.get("content")
    if isinstance(content, list):
        content = list(content)
        summary_block = meta.get("summary_block")
        if (meta.get("summary")
                and isinstance(summary_block, int)
                and not isinstance(summary_block, bool)
                and 0 <= summary_block < len(content)):
            # 旧摘要：先按 summary_block 只取摘要文本块（之后不再剥离注入下标）
            content = [content[summary_block]]
        else:
            indices = _injected_indices(meta)
            if indices:
                for i in sorted(
                    (i for i in indices if 0 <= i < len(content)), reverse=True
                ):
                    del content[i]
        new_msg["content"] = content
    return new_msg


def filter_legacy_messages(messages: list[dict]) -> list[dict]:
    """过滤旧格式基线残留（只读、幂等）：返回副本，不改原消息/jsonl。

    - 丢弃 ``meta.dynamic_context`` 为真的消息（旧 diff / 旧环境 system）；
    - 旧摘要先按 ``meta.summary_block`` 只取摘要文本块（无该键再退化为剥除注入下标）；
    - 其余 user 消息按 ``injected_blocks ∪ user_layer_blocks`` 剥除旧注入前缀块；
    - 副本的 ``meta`` 删除 6 个旧基线键，保留 ``summary`` / ``persist_history`` /
      ``compaction`` / ``valid`` / ``attachment`` / ``separate`` 等。
    """
    out: list[dict] = []
    for msg in messages or []:
        filtered = _filter_one(msg)
        if filtered is not None:
            out.append(filtered)
    return out


def _user_block_text(block: Any) -> str:
    if isinstance(block, dict):
        return str(block.get("text") or "")
    if isinstance(block, str):
        return block
    return ""


def _is_anchorable_user(msg: Any) -> bool:
    """可锚定 user：跳过附件消息（attachment/separate）与纯 tool_result 消息。"""
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    meta = msg.get("meta") or {}
    if meta.get("attachment") or meta.get("separate"):
        return False
    content = msg.get("content")
    if isinstance(content, list):
        if not content:
            return False
        if all(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content
        ):
            return False
    return True


def has_anchorable_user(messages: list[dict]) -> bool:
    """消息列表里是否有可承载 user_blocks 注入的 user 消息。"""
    return any(_is_anchorable_user(m) for m in messages or [])


def inject_user_blocks(messages: list[dict], user_blocks: Any) -> list[dict]:
    """在首条可锚定 user 的 content 前注入 user_blocks（虚拟、不写 meta 标记）。

    ``user_blocks`` 为 ``[{"kind", "text"}]``（或文本字符串）。不修改原消息/原列表；
    找不到锚点时在消息列表前插入一条虚拟 user 消息承载。**本身不幂等**，只对纯消息
    输入调用一次（由 ``_prepare_messages_for_llm`` / ``request_view`` 单入口保证）。
    """
    texts = [t for t in (_user_block_text(b) for b in (user_blocks or [])) if t]
    if not texts:
        return [dict(m) if isinstance(m, dict) else m for m in messages]
    injected = [{"type": "text", "text": t} for t in texts]
    out: list[dict] = [dict(m) if isinstance(m, dict) else m for m in messages]
    anchor = next(
        (i for i, m in enumerate(out) if _is_anchorable_user(m)), None
    )
    if anchor is None:
        return [{"role": "user", "content": injected}] + out
    msg = out[anchor]
    content = msg.get("content")
    if isinstance(content, str):
        original: list = [{"type": "text", "text": content}] if content else []
    elif isinstance(content, list):
        original = list(content)
    elif content is None:
        original = []
    else:
        original = [{"type": "text", "text": str(content)}]
    new_msg = dict(msg)
    new_msg["content"] = injected + original
    out[anchor] = new_msg
    return out


def request_view(messages: list[dict], state: Any) -> list[dict]:
    """纯消息输入 → 请求视图：一次幂等旧格式过滤 + 一次 user_blocks 虚拟注入。"""
    state = state if isinstance(state, dict) else {}
    filtered = filter_legacy_messages(messages)
    return inject_user_blocks(filtered, state.get("user_blocks") or [])
