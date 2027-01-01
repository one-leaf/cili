"""ConversationStore - runner 消息状态层（Step 2 抽取）。

从 BaseSessionRunner 抽出的纯消息逻辑：messages 所有权、序列化、pad、invalidate、
usage 存储。不持有 LLM client / tools / 回调 —— 这些属 Runner 与 Loop。

交互模式下 `messages` 与 `session.messages` 共享同一引用，
本层只做原地修改，持久化时机（flush/checkpoint）由调用方决策。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from core.fs_utils import atomic_write_json
from core.session.session import INTERNAL_META_FIELDS as INTERNAL_META
from core.session.session import (
    USER_TEXT_SKIP_META,
    generate_short_id,
    is_message_in_context,
)
from core.session.session_format import INDEX_FILE
from core.time_utils import now_str
from core.usage import COUNTER_KEYS, add_usage

logger = logging.getLogger(__name__)

# 速度滚动平均的权重上限（秒）：达到上限后旧样本按比例衰减，
# 均值反映近期调用的实际速度而非全会话历史
SPEED_WEIGHT_CAP = 120.0


def _is_turn_boundary(msg: dict) -> bool:
    """真实用户回合起点：user、非合成/附件/摘要、非 tool_result。"""
    if msg.get("role") != "user" or not is_message_in_context(msg):
        return False
    meta = msg.get("_meta") or {}
    if any(meta.get(key) for key in USER_TEXT_SKIP_META):
        return False
    content = msg.get("content")
    if isinstance(content, list) and not content:
        return False
    if isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "tool_result"
        for block in content
    ):
        return False
    return True


def _project_request_messages(messages: list[dict]) -> list[dict]:
    """丢弃上一回合的 ``scope:"turn"`` 合成消息。

    autonomous 没有真实 user 时，边界退到最后一条 pinned；再没有就取 0
    （宁可多留，不把 wrapup / 预算提示全部投掉）。``agent_wrapup`` 不标
    ``scope:"turn"``，因此不会被这里丢掉。
    """
    boundary = None
    for i, msg in enumerate(messages):
        if _is_turn_boundary(msg):
            boundary = i
    if boundary is None:
        for i, msg in enumerate(messages):
            if (msg.get("_meta") or {}).get("pinned"):
                boundary = i
    if boundary is None:
        boundary = 0

    projected: list[dict] = []
    for i, msg in enumerate(messages):
        meta = msg.get("_meta") or {}
        if i < boundary and meta.get("scope") == "turn":
            continue
        projected.append(msg)
    return projected


class ConversationStore:
    """消息状态与序列化逻辑，与执行层（Runner/Loop）解耦。"""

    def __init__(
        self,
        messages: list[dict] | None = None,
        session: Any = None,
        session_dir: Path | None = None,
    ):
        self.messages: list[dict] = messages if messages is not None else []
        # 可空：interactive 由 SessionRunner 注入 SessionStore，autonomous/直连 BaseSessionRunner 为 None
        self.session = session
        self.session_dir = session_dir
        self._usage: dict[str, float] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "api_calls": 0,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
        }

    def set_session(self, session: Any) -> None:
        """会话切换等重绑 session 时同步，保持本层引用与 SessionRunner 一致。"""
        self.session = session

    # ─── 消息写入 ─────────────────────────────────────────────────

    def add_message(self, role: str, content: Any, meta: dict | None = None) -> None:
        """追加一条消息；交互模式下仅置脏，落盘由迭代/回合边界的 flush()/save() 批量完成。

        有 session 时委托 ``SessionStore.add_message``（唯一实现，统一注入 id/created_at
        与脏标记语义）；无 session（autonomous 直连）时本地追加。
        """
        if self.session is not None:
            self.session.add_message(role, content, meta=meta)
            return
        meta = dict(meta) if meta else {}
        meta.setdefault("id", generate_short_id())
        self.messages.append({"role": role, "content": content, "_meta": meta})

    def invalidate_all_messages(self) -> int:
        """标记全部消息无效（_meta.valid=False）；新格式同时记入 invalidated_ids。"""
        count = 0
        invalidated_ids: list[str] = []
        for msg in self.messages:
            meta = msg.get("_meta", {})
            if meta.get("valid") is not False:
                meta["valid"] = False
                count += 1
                mid = meta.get("id")
                if isinstance(mid, str) and mid:
                    invalidated_ids.append(mid)
        session = self.session
        if (invalidated_ids and session is not None
                and getattr(session, "_new_format", False) is True):
            session.add_invalidated_ids(invalidated_ids)
        return count

    # ─── 序列化 ──────────────────────────────────────────────────

    @staticmethod
    def is_message_in_context(msg: dict) -> bool:
        """保留为静态入口；规则定义在 ``core.session.session.is_message_in_context``。"""
        return is_message_in_context(msg)

    def get_valid_messages(self, strip_meta: bool = True) -> list[dict]:
        """过滤无效消息；strip_meta=True 时剥除内部 _meta 字段。

        Thinking 块保留（Anthropic 多轮上下文要求）。strip_meta=False 供
        _resolve_tool_results 等中间处理。
        """
        result = []

        for msg in self.messages:
            if not self.is_message_in_context(msg):
                continue
            meta = msg.get("_meta", {})

            role = msg.get("role")
            content = msg.get("content", "")

            if not isinstance(content, list):
                if strip_meta:
                    clean_msg = {"role": role, "content": content}
                    if meta:
                        stripped_meta = {k: v for k, v in meta.items() if k not in INTERNAL_META}
                        if stripped_meta:
                            clean_msg["_meta"] = stripped_meta
                else:
                    clean_msg = dict(msg)
                result.append(clean_msg)
                continue

            clean_blocks = []
            for block in content:
                clean_block = dict(block)
                if strip_meta and "_meta" in clean_block:
                    stripped_block_meta = {
                        k: v for k, v in clean_block["_meta"].items() if k not in INTERNAL_META
                    }
                    if stripped_block_meta:
                        clean_block["_meta"] = stripped_block_meta
                    else:
                        del clean_block["_meta"]
                clean_blocks.append(clean_block)

            if clean_blocks:
                clean_msg = {"role": role, "content": clean_blocks}
                if strip_meta:
                    if meta:
                        stripped_meta = {k: v for k, v in meta.items() if k not in INTERNAL_META}
                        if stripped_meta:
                            clean_msg["_meta"] = stripped_meta
                else:
                    if meta:
                        clean_msg["_meta"] = dict(meta)
                result.append(clean_msg)

        return result

    def get_messages_with_header(self) -> list[dict]:
        """供 LLM 调用的有效消息（保留 _meta，由 Runner 后续剥除）。

        请求组装时做 turn 级投影：``scope:"turn"`` 的合成消息只保留当前回合的，
        ``agent_wrapup`` 不进入父会话上下文。
        """
        return _project_request_messages(self.get_valid_messages(strip_meta=False))

    def count_messages_tokens(self, messages: list[dict]) -> int:
        """统计消息 token 数（委托 core.compression）。"""
        from core.compression import count_messages_tokens
        return count_messages_tokens(messages)

    @staticmethod
    def find_split_by_user_messages(messages: list[dict], keep_user_count: int) -> int:
        """Find split point keeping last N user messages.

        优先按纯文本 user 消息（交互模式语义：保留最近 N 轮用户提问）；
        worker/lite autonomous 模式的 user 消息多为 pinned string（任务/检查提示）
        或 list content（tool_result、预算提示），纯文本非 pinned 可能为零，
        此时退回按「全部非 pinned user 消息」切分，否则 full compact 永不触发、
        长任务上下文无限增长。
        """
        user_text_indices = []
        user_any_indices = []
        for i, msg in enumerate(messages):
            meta = msg.get("_meta", {})
            if meta.get("pinned"):
                continue
            # 附件 / 摘要 / 动态注入不是真实用户输入，不能占用 KEEP_USER_MESSAGES 名额
            if meta.get("attachment") or meta.get("separate"):
                continue
            if meta.get("summary") or meta.get("dynamic_context"):
                continue
            if meta.get("time_context"):
                continue
            if msg.get("role") != "user":
                continue
            content = msg.get("content", "")
            user_any_indices.append(i)
            if isinstance(content, str):
                user_text_indices.append(i)

        if len(user_text_indices) > keep_user_count:
            split_idx = user_text_indices[-keep_user_count]
        elif len(user_any_indices) > keep_user_count:
            split_idx = user_any_indices[-keep_user_count]
        else:
            return 0

        return ConversationStore.adjust_split_for_tool_rounds(messages, split_idx)

    @staticmethod
    def adjust_split_for_tool_rounds(messages: list[dict], split_idx: int) -> int:
        """Don't tear a tool round in half.

        最后一个被压缩的消息不能是 assistant tool_use（它的 tool_result 会被保留），
        第一条被保留的消息不能是 user tool_result（它的 tool_use 会被压缩）。
        回退到轮起点为止，而不是一路退回 0——否则全链式历史永远切不动。
        """
        while split_idx > 0:
            prev = messages[split_idx - 1]
            prev_content = prev.get("content", [])
            if prev.get("role") == "assistant" and isinstance(prev_content, list) and any(
                b.get("type") == "tool_use" for b in prev_content
            ):
                split_idx -= 1
                continue
            msg = messages[split_idx]
            content = msg.get("content", [])
            if msg.get("role") == "user" and isinstance(content, list) and any(
                b.get("type") == "tool_result" for b in content
            ):
                split_idx -= 1
                continue
            break
        return split_idx

    def find_split_by_token_budget(self, messages: list[dict], keep_tokens: int) -> int:
        """从最新消息向前保留约 keep_tokens，返回第一条被保留消息的下标。

        切分点仍避开 tool_use/tool_result 边界；可能落在某一轮中间（保留工具链尾部）。
        """
        if not messages or keep_tokens <= 0:
            return 0
        total = 0
        split_idx = len(messages)
        for i in range(len(messages) - 1, -1, -1):
            tokens = self.count_messages_tokens([messages[i]])
            if total + tokens > keep_tokens and split_idx < len(messages):
                break
            total += tokens
            split_idx = i
        return ConversationStore.adjust_split_for_tool_rounds(messages, split_idx)

    # ─── 持久化 ──────────────────────────────────────────────────

    def save_messages(self, metadata: dict | None = None, session_id: str = "") -> None:
        """保存消息到磁盘。

        interactive 统一由 SessionStore 按 3 文件布局持久化（commits 视图）；
        无 session（worker/lite / 直连 BaseAgent）走旧 index.json 格式。
        """
        if self.session is not None:
            self.session.save()
            return

        if not self.session_dir:
            return

        self.session_dir.mkdir(parents=True, exist_ok=True)
        session_file = self.session_dir / INDEX_FILE

        existing: dict = {}
        if session_file.exists():
            try:
                with open(session_file, "r", encoding="utf-8") as f:
                    existing = json.load(f)
            except Exception:
                existing = {}

        data = {
            "session_id": session_id or self.session_dir.name,
            "messages": self.messages,
            "name": existing.get("name", ""),
            "metadata": metadata if metadata is not None else existing.get("metadata", {}),
        }

        try:
            atomic_write_json(session_file, data)
        except Exception as e:
            logger.error(f"Failed to save messages: {e}")

    def load_messages(self) -> bool:
        """从 session_dir/index.json 加载消息。文件不存在返回 False。"""
        if not self.session_dir:
            return False

        session_file = self.session_dir / INDEX_FILE
        if not session_file.exists():
            return False

        try:
            with open(session_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.messages = data.get("messages", [])
            return True
        except Exception as e:
            logger.error(f"Failed to load messages: {e}")
            return False

    def invalidate_message_cache(self) -> None:
        """压缩等原地修改 messages 后，失效 session 的 valid 缓存。

        interactive 下 messages 与 session.messages 共享同一引用，
        压缩直接改 block/_meta 不经过 add_message，必须手动 mark_dirty，
        否则 web_api 的 token 估算一直拿到过期快照（C1）。
        """
        if self.session is not None:
            self.session.mark_dirty()

    def pad_dangling_tool_results(self) -> None:
        """为悬挂的 tool_use 补充占位 tool_result（原地修改 messages）。

        Anthropic API 要求每个 tool_use 必须在下一条 user 消息中得到
        tool_result 回应，否则返回 400。中途停止等中断场景会留下未回应的
        tool_use 并随会话持久化，导致该会话后续所有 LLM 调用失败。
        在每次 LLM 调用前修补，修补结果随下次保存持久化，可自愈历史损坏。
        """
        answered: set[str] = set()
        for msg in self.messages:
            if msg.get("_meta", {}).get("valid") is False:
                continue
            content = msg.get("content", "")
            if not isinstance(content, list):
                continue
            if msg.get("role") == "user":
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        answered.add(block.get("tool_use_id"))

        dangling: list[tuple[int, str]] = []  # (assistant 消息索引, tool_use_id)
        for idx, msg in enumerate(self.messages):
            if msg.get("_meta", {}).get("valid") is False:
                continue
            if msg.get("role") != "assistant":
                continue
            content = msg.get("content", "")
            if not isinstance(content, list):
                continue
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    if block.get("id") not in answered:
                        dangling.append((idx, block.get("id")))

        if not dangling:
            return

        logger.warning(f"[Agent] 检测到 {len(dangling)} 个未回应的 tool_use，补充占位结果")
        # 倒序插入，避免索引失效；连续 user 消息由 adapter 的
        # merge_consecutive_same_role 合并，不会违反 API 的角色交替要求
        for idx, tool_use_id in reversed(dangling):
            placeholder = {
                "type": "tool_result",
                "tool_use_id": tool_use_id,
                "content": "[interrupted]",
                "is_error": True,
            }
            self.messages.insert(
                idx + 1,
                {"role": "user", "content": [placeholder], "_meta": {"id": generate_short_id()}},
            )

    # ─── usage ───────────────────────────────────────────────────

    def update_usage(
        self,
        input_tokens: int = 0,
        output_tokens: int = 0,
        api_calls: int = 0,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        duration: float | None = None,
        ttft: float | None = None,
        model: str = "",
        kind: str = "main",
    ) -> None:
        """累计 usage 统计；带 duration 时按单次调用更新速度滚动平均。

        ``model`` 非空时同步累计 per-model 分桶（_usage["models"]，随 sync 持久化）。
        ``kind`` 为调用来源（main 主回合 / compact 摘要与 handoff），同步累计
        到 _usage["kinds"]，供上下文报告拆桶；总数仍等于各桶相加。
        Models 分桶随 _usage 覆盖式写入 session.metadata["usage"]，无需单独同步。

        duration 为本次 LLM 调用墙钟时长，ttft 为流式首 token 延迟。
        速度 = tokens / 对应时段（有 ttft 时预填充用 ttft、生成用其余时长），
        按时长加权并入 _usage 内的滚动平均（prefill_speed_weight /
        generation_speed_weight 为各自支撑均值的有效权重秒数，上限
        SPEED_WEIGHT_CAP）。速度随 _usage 持久化与恢复，不依赖进程存活的时间戳。
        """
        self._usage["input_tokens"] += input_tokens
        self._usage["output_tokens"] += output_tokens
        self._usage["api_calls"] += api_calls
        self._usage["cache_read_tokens"] += cache_read_tokens
        self._usage["cache_creation_tokens"] += cache_creation_tokens

        bucket = self._usage.setdefault("kinds", {}).setdefault(
            kind, {key: 0 for key in COUNTER_KEYS}
        )
        bucket["input_tokens"] += input_tokens
        bucket["output_tokens"] += output_tokens
        bucket["api_calls"] += api_calls
        bucket["cache_read_tokens"] += cache_read_tokens
        bucket["cache_creation_tokens"] += cache_creation_tokens

        if model:
            models: dict = self._usage.setdefault("models", {})
            bucket: dict = models.setdefault(model, {
                "input_tokens": 0, "output_tokens": 0, "api_calls": 0,
                "cache_read_tokens": 0, "cache_creation_tokens": 0,
            })
            bucket["input_tokens"] += input_tokens
            bucket["output_tokens"] += output_tokens
            bucket["api_calls"] += api_calls
            bucket["cache_read_tokens"] += cache_read_tokens
            bucket["cache_creation_tokens"] += cache_creation_tokens

        if not api_calls or not duration or duration <= 0:
            return
        prefill_window = ttft if ttft and 0 < ttft < duration else duration
        self._merge_speed("prefill_speed", input_tokens / prefill_window, prefill_window)
        gen_window = duration - (ttft or 0)
        if gen_window > 0:
            self._merge_speed("generation_speed", output_tokens / gen_window, gen_window)

    def _merge_speed(self, key: str, sample: float, window: float) -> None:
        """单次调用速度样本按时长加权并入滚动平均（各速度键独立维护权重）。"""
        if sample <= 0 or window <= 0:
            return
        weight_key = f"{key}_weight"
        weight = self._usage.get(weight_key, 0.0)
        mean = self._usage.get(key, 0.0)
        mean = (mean * weight + sample * window) / (weight + window)
        self._usage[key] = round(mean, 2)
        self._usage[weight_key] = round(min(weight + window, SPEED_WEIGHT_CAP), 3)

    def merge_usage(self, sub_usage: dict) -> None:
        """并入一份 usage 快照（计数器 + per-model 分桶）。

        用于两个场景：epoch 续任时播种上一 epoch 的累计用量；子代理执行记录
        在读取会话总量时聚合。速度滚动平均不参与合并。
        """
        add_usage(self._usage, sub_usage)

    def get_usage(self) -> dict:
        """返回 usage 快照拷贝（速度为按调用计速的滚动平均，无样本时为 0）。"""
        usage = self._usage.copy()
        usage.setdefault("prefill_speed", 0)
        usage.setdefault("generation_speed", 0)
        return usage

    def sync_to_session(self) -> None:
        """同步 metadata/usage 到 session（无 sm 时为空操作）。"""
        if self.session is None:
            return
        self.session.metadata["updated_at"] = now_str()
        self.session.metadata["usage"] = self.get_usage()
        self.session.mark_dirty()
